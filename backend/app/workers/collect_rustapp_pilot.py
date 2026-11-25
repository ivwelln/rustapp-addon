"""Collect a local, read-only sample from the RustApp dashboard."""

import asyncio
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from argparse import ArgumentParser
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from fcntl import LOCK_EX, LOCK_NB, flock
from itertools import count
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from pydantic import ValidationError
from pydantic_settings import SettingsError

from app.clients.rustapp.client import (
    RUSTAPP_BASE_URL,
    RUSTAPP_COURT_MIRROR_URL,
    RustAppClient,
    create_rustapp_http_client,
)
from app.clients.rustapp.exceptions import RustAppHTTPError, RustAppTransportError
from app.clients.rustapp.macos_transport import open_macos_transport
from app.clients.rustapp.retry_after import parse_retry_after
from app.core.config import Settings

ROOT = Path(__file__).resolve().parents[3]
DAY_SECONDS = 86_400
DAY_MS = DAY_SECONDS * 1000
WINDOW_MS = 7 * DAY_MS
REQUEST_LIMIT = 200
DAILY_REQUEST_LIMIT = 100
MIN_INTERVAL = 5
RATE_LIMIT_PAUSE = 3600
ERROR_PAUSE = 900
GROUP_SIZE = 5
CANDIDATE_LIMIT = 10
PAGE_LIMIT = 5
DEFAULT_REASONS = ("cheat", "cheats", "чит", "читы", "использование читов")
type Record = dict[str, Any]
type QueryValue = str | int | bool | list[str]
type Params = dict[str, QueryValue]


class CollectionStopped(Exception):
    """The current run stopped without discarding progress."""


class CollectionHTTPStopped(CollectionStopped):
    def __init__(self, status_code: int, path: str) -> None:
        self.status_code = status_code
        super().__init__(f"RustApp вернул HTTP {status_code} для {path}.")


def epoch_ms() -> int:
    return time.time_ns() // 1_000_000


def iso_time(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, UTC).isoformat()


def resume_time(seconds: float) -> str:
    try:
        return datetime.fromtimestamp(seconds, UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return "окончания срока, указанного RustApp"


def timestamp(value: Any) -> int | None:
    if type(value) is int and 1_000_000_000_000 <= value < 10_000_000_000_000:
        return value
    return None


def player_id(value: Any) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{17}", value):
        return value
    return None


def normalize_reason(value: str) -> str:
    return " ".join(value.casefold().split())


def write_local(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class Candidate:
    group: str
    steam_id: str
    anchor_ms: int
    event_id: int | str | None
    server_ids: tuple[int, ...]
    clear_checks: int = 0


class RequestBudget:
    """Shared by all research runs. The caller holds the workspace collection lock."""

    def __init__(self, db: sqlite3.Connection, *, enforce_daily_limit: bool = True) -> None:
        self.db = db
        self.enforce_daily_limit = enforce_daily_limit
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS throttle (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                paused_until REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS request_attempts (started_at REAL NOT NULL);
            INSERT OR IGNORE INTO throttle (id) VALUES (1);
            """)

    async def reserve(self) -> None:
        now = time.time()
        paused_until = self.db.execute("SELECT paused_until FROM throttle WHERE id = 1").fetchone()[
            0
        ]
        if paused_until > now:
            raise CollectionStopped(f"Общая пауза RustApp до {resume_time(paused_until)}.")

        with self.db:
            self.db.execute(
                "DELETE FROM request_attempts WHERE started_at <= ?", (now - DAY_SECONDS,)
            )
        count, oldest, latest = self.db.execute(
            "SELECT COUNT(*), MIN(started_at), MAX(started_at) FROM request_attempts"
        ).fetchone()
        if self.enforce_daily_limit and count >= DAILY_REQUEST_LIMIT:
            raise CollectionStopped(
                f"Общий лимит {DAILY_REQUEST_LIMIT} запросов за 24 часа исчерпан. "
                f"Следующий запрос после {resume_time(oldest + DAY_SECONDS)}."
            )
        if latest is not None and (delay := latest + MIN_INTERVAL - now) > 0:
            await asyncio.sleep(delay)
        # Count attempts before sending, including requests that time out or get interrupted.
        with self.db:
            self.db.execute("INSERT INTO request_attempts VALUES (?)", (time.time(),))

    def pause(self, seconds: float) -> float:
        with self.db:
            return self.db.execute(
                """
                UPDATE throttle SET paused_until = MAX(paused_until, ?)
                WHERE id = 1 RETURNING paused_until
                """,
                (time.time() + seconds,),
            ).fetchone()[0]


class Archive:
    def __init__(
        self,
        directory: Path,
        db: sqlite3.Connection,
        *,
        budget: RequestBudget,
        project_id: int,
        reasons: tuple[str, ...],
        request_limit: int | None = REQUEST_LIMIT,
    ) -> None:
        self.db = db
        self.budget = budget
        self.request_limit = request_limit
        self.directory = directory
        self.raw = directory / "raw"
        self.raw.mkdir(mode=0o700, exist_ok=True)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS run (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                project_id INTEGER NOT NULL,
                reasons TEXT NOT NULL,
                as_of_ms INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_at REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS responses (
                key TEXT PRIMARY KEY,
                path TEXT NOT NULL,
                params TEXT NOT NULL,
                fetched_at_ms INTEGER NOT NULL
            );
            """)
        self.project_id = project_id
        reason_json = json.dumps(reasons, ensure_ascii=False)
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO run (id, project_id, reasons, as_of_ms) VALUES (1, ?, ?, ?)",
                (project_id, reason_json, epoch_ms()),
            )
        stored_project, stored_reasons, self.as_of_ms = self.db.execute(
            "SELECT project_id, reasons, as_of_ms FROM run WHERE id = 1"
        ).fetchone()
        if (stored_project, stored_reasons) != (project_id, reason_json):
            raise CollectionStopped(
                "Этот каталог уже привязан к другому проекту или набору причин. "
                "Выбери новое имя через --run."
            )

    @property
    def attempts(self) -> int:
        return self.db.execute("SELECT attempts FROM run WHERE id = 1").fetchone()[0]

    async def reserve_request(self) -> None:
        attempts, next_at = self.db.execute(
            "SELECT attempts, next_at FROM run WHERE id = 1"
        ).fetchone()
        if self.request_limit is not None and attempts >= self.request_limit:
            raise CollectionStopped(
                f"Исчерпан предел в {self.request_limit} запросов для этого сбора."
            )
        delay = next_at - time.time()
        if delay > 30:
            raise CollectionStopped(f"Пауза перед следующим запросом до {resume_time(next_at)}.")
        if delay > 0:
            await asyncio.sleep(delay)
        await self.budget.reserve()
        with self.db:
            self.db.execute("UPDATE run SET attempts = attempts + 1 WHERE id = 1")

    def summary(self, data: Record) -> None:
        data["requests_used"] = self.attempts
        write_local(
            self.directory / "summary.json",
            (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode(),
        )


class Collector:
    def __init__(self, client: RustAppClient, archive: Archive) -> None:
        self.client = client
        self.archive = archive

    async def get(
        self,
        path: str,
        *,
        retain: Callable[[Record], Record] | None = None,
        **params: QueryValue,
    ) -> Record:
        args = json.dumps(params, sort_keys=True, separators=(",", ":"))
        key = hashlib.sha256(f"{path}\n{args}".encode()).hexdigest()
        raw_path = self.archive.raw / f"{key}.json"
        db = self.archive.db
        # A file left by a stopped run can be indexed without sending the request again.
        if raw_path.is_file():
            content = raw_path.read_bytes()
            fetched_at_ms = raw_path.stat().st_mtime_ns // 1_000_000
        else:
            for attempt in range(3):
                await self.archive.reserve_request()
                try:
                    response = await self.client.get(path, params=params)
                    break
                except RustAppHTTPError as exc:
                    retry_after = parse_retry_after(exc.retry_after)
                    server_error = 500 <= exc.status_code < 600
                    if exc.status_code in (403, 429) or (server_error and retry_after is not None):
                        fallback = (
                            RATE_LIMIT_PAUSE if exc.status_code in (403, 429) else ERROR_PAUSE
                        )
                        delay = fallback if retry_after is None else max(60, retry_after)
                        paused_until = self.archive.budget.pause(delay)
                        raise CollectionStopped(
                            f"RustApp вернул HTTP {exc.status_code}. "
                            f"Все выгрузки приостановлены до {resume_time(paused_until)}."
                        ) from None
                    if server_error:
                        if attempt < 2:
                            continue
                        self.archive.budget.pause(ERROR_PAUSE)
                    raise CollectionHTTPStopped(exc.status_code, path) from None
                except RustAppTransportError as exc:
                    if attempt == 2:
                        self.archive.budget.pause(ERROR_PAUSE)
                        raise CollectionStopped(str(exc)) from None
            content = response.content
            fetched_at_ms = epoch_ms()

        try:
            data = json.loads(content)
        except (ValueError, UnicodeError):
            raise CollectionStopped(f"RustApp вернул некорректный JSON для {path}.") from None
        if not isinstance(data, dict):
            raise CollectionStopped(f"Неожиданный формат ответа RustApp для {path}.")
        if not raw_path.is_file():
            if retain is not None:
                data = retain(data)
                content = json.dumps(data, ensure_ascii=False).encode()
            write_local(raw_path, content)
        with db:
            db.execute(
                "INSERT OR IGNORE INTO responses VALUES (?, ?, ?, ?)",
                (key, path, args, fetched_at_ms),
            )
        return data

    async def pages(
        self,
        path: str,
        *,
        size: int,
        params: Params,
        stop_when: Callable[[list[Record]], bool] | None = None,
        max_pages: int | None = PAGE_LIMIT,
    ) -> tuple[list[Record], bool]:
        records: list[Record] = []
        previous_pages: set[bytes] = set()
        for page in count() if max_pages is None else range(max_pages):
            data = await self.get(path, page=page, limit=size, **params)
            results = data.get("results")
            if not isinstance(results, list) or not all(isinstance(row, dict) for row in results):
                raise CollectionStopped(f"Неожиданный формат списка RustApp для {path}.")
            if "page" in data and data["page"] != page:
                raise CollectionStopped(f"RustApp вернул неверный номер страницы для {path}.")
            limit = data.get("limit", size)
            if type(limit) is not int or limit < 1:
                raise CollectionStopped(f"RustApp вернул неверный размер страницы для {path}.")
            signature = hashlib.sha256(json.dumps(results, sort_keys=True).encode()).digest()
            if signature in previous_pages:
                break
            previous_pages.add(signature)
            for row in results:
                project_id = row.get("project_id")
                if project_id is not None and project_id != self.archive.project_id:
                    raise CollectionStopped(f"RustApp вернул запись другого проекта для {path}.")
            records.extend(results)
            total = data.get("total")
            if (type(total) is int and len(records) >= total) or len(results) < limit:
                return records, True
            if stop_when is not None and stop_when(records):
                break
        return records, False


def candidate(row: Record, group: str, *, steam_id: Any) -> Candidate | None:
    steam = player_id(steam_id)
    date = timestamp(row.get("created_at"))
    if steam is None or date is None:
        return None
    servers = row.get("server_ids")
    if not isinstance(servers, list):
        servers = [row.get("server_id")]
    server_ids = tuple(sorted({i for i in servers if type(i) is int and i > 0}))
    event_id = row.get("id")
    return Candidate(
        group, steam, date, event_id if type(event_id) in (int, str) else None, server_ids
    )


async def discover(
    collector: Collector, reasons: tuple[str, ...], summary: Record, *, bans_only: bool
) -> tuple[list[Candidate], list[Candidate]]:
    archive = collector.archive
    since = archive.as_of_ms - 30 * DAY_MS
    bans, bans_complete = await collector.pages(
        "/ban/browse",
        size=50,
        params={
            "project_id": archive.project_id,
            "created_from": since,
            "created_to": archive.as_of_ms,
            "sort_by": "created",
        },
    )
    summary["discovery"] = {
        "ban_rows": len(bans),
        "ban_pagination_complete": bans_complete,
    }
    reason_counts: dict[str, int] = {}
    suspects: dict[str, Candidate] = {}
    banned_ids: set[str] = set()
    for row in sorted(
        bans, key=lambda entry: timestamp(entry.get("created_at")) or 0, reverse=True
    ):
        item = candidate(row, "ban_candidate", steam_id=row.get("steam_id"))
        if item is None or not since <= item.anchor_ms <= archive.as_of_ms:
            continue
        banned_ids.add(item.steam_id)
        reason = row.get("reason")
        if not isinstance(reason, str):
            continue
        reason = normalize_reason(reason)
        reason_counts[reason] = reason_counts.get(reason, 0) + 1
        if reason in reasons and not row.get("unban_client_id"):
            suspects.setdefault(item.steam_id, item)
    summary["discovery"]["ban_reasons"] = reason_counts
    summary["discovery"]["ban_candidates"] = len(suspects)
    if bans_only:
        return list(suspects.values()), []

    checks, checks_complete = await collector.pages("/check/browse", size=50, params={})
    summary["discovery"]["check_rows"] = len(checks)
    summary["discovery"]["check_pagination_complete"] = checks_complete
    controls: dict[str, Candidate] = {}
    clear_events: dict[str, set[int | str]] = {}
    for row in sorted(
        checks, key=lambda entry: timestamp(entry.get("created_at")) or 0, reverse=True
    ):
        suspect = row.get("suspect")
        steam_id = suspect.get("steam_id") if isinstance(suspect, dict) else row.get("steam_id")
        item = candidate(row, "passed_check", steam_id=steam_id)
        finished = timestamp(row.get("finished_at"))
        if (
            item is None
            or row.get("status") != "FinishedClear"
            or finished is None
            or not since <= item.anchor_ms <= finished <= archive.as_of_ms
            or item.steam_id in banned_ids
        ):
            continue
        # Rows are newest first, so the last qualifying check gives the earliest cutoff we saw.
        controls[item.steam_id] = item
        if isinstance(item.event_id, (int, str)):
            clear_events.setdefault(item.steam_id, set()).add(item.event_id)
    ranked = sorted(
        (
            replace(item, clear_checks=len(clear_events.get(steam_id, ())))
            for steam_id, item in controls.items()
        ),
        key=lambda item: (-item.clear_checks, -item.anchor_ms),
    )
    summary["discovery"]["passed_check_candidates"] = len(ranked)
    return list(suspects.values()), ranked


async def session_for(collector: Collector, item: Candidate) -> tuple[Record | None, bool]:
    earliest = item.anchor_ms - WINDOW_MS

    def relevant(rows: list[Record]) -> list[Record]:
        return [
            row
            for row in rows
            if (start := timestamp(row.get("connected_at"))) is not None
            and earliest <= start < item.anchor_ms
            and (not item.server_ids or row.get("server_id") in item.server_ids)
        ]

    def window_covered(rows: list[Record]) -> bool:
        dates = [timestamp(row.get("connected_at")) for row in rows]
        known_dates = [date for date in dates if date is not None]
        return (
            bool(known_dates)
            and len(known_dates) == len(dates)
            and known_dates == sorted(known_dates, reverse=True)
            and (known_dates[-1] < earliest or bool(relevant(rows)))
        )

    sessions, complete = await collector.pages(
        f"/players/{item.steam_id}/session-history", size=20, params={}, stop_when=window_covered
    )
    closest = max(relevant(sessions), key=lambda row: row["connected_at"], default=None)
    return closest, complete or (bool(sessions) and window_covered(sessions))


async def collect_pilot(
    collector: Collector, reasons: tuple[str, ...], *, bans_only: bool = False
) -> None:
    archive = collector.archive
    summary: Record = {
        "project_id": archive.project_id,
        "as_of_utc": iso_time(archive.as_of_ms),
        "cheat_reasons": reasons,
        "bans_only": bans_only,
        "status": "interrupted",
        "screened": [],
        "players": [],
    }
    try:
        groups = await discover(collector, reasons, summary, bans_only=bans_only)
        selected: list[Candidate] = []
        for group in groups:
            group_count = 0
            for item in group[:CANDIDATE_LIMIT]:
                session, complete = await session_for(collector, item)
                license_value = session.get("is_license") if session is not None else None
                license_kind = (
                    "pirated"
                    if license_value is False
                    else "licensed"
                    if license_value is True
                    else "unknown"
                )
                summary["screened"].append(
                    {
                        **asdict(item),
                        "client_kind": license_kind,
                        "session_connected_at_ms": session["connected_at"] if session else None,
                        "session_server_id": session.get("server_id") if session else None,
                        "session_search_complete": complete,
                    }
                )
                if license_value is False and complete:
                    selected.append(item)
                    group_count += 1
                    if group_count == GROUP_SIZE:
                        break

        if selected:
            ids = {item.steam_id for item in selected}
            profiles = await collector.get(
                "/players/browse-full",
                page=0,
                limit=len(ids),
                offline=True,
                sort="created_at",
                **{"steam_ids[]": sorted(ids)},
            )
            results = profiles.get("results")
            if not isinstance(results, list):
                raise CollectionStopped("RustApp вернул неожиданный список профилей.")
            found = {
                player_id(row.get("steam_id"))
                for row in results
                if isinstance(row, dict)
                and row.get("project_id", archive.project_id) == archive.project_id
            }
            if not found <= ids or len(found) != len(results):
                raise CollectionStopped("RustApp вернул неожиданный список профилей.")
            summary["batch_profiles_found"] = len(found)
        for item in selected:
            path = f"/players/{item.steam_id}"
            window = {"time_from": item.anchor_ms - WINDOW_MS, "time_to": item.anchor_ms - 1}
            details = await collector.get(f"{path}/details")
            detail_player = details.get("player")
            if (
                not isinstance(detail_player, dict)
                or detail_player.get("steam_id") != item.steam_id
                or detail_player.get("project_id", archive.project_id) != archive.project_id
            ):
                raise CollectionStopped(f"RustApp вернул неожиданный профиль для {path}.")
            await collector.get(f"{path}/stats", **window)
            kills, complete = await collector.pages(f"{path}/kill-feed", size=25, params=window)
            dated = [
                row
                for row in kills
                if (date := timestamp(row.get("created_at"))) is not None
                and window["time_from"] <= date <= window["time_to"]
            ]
            summary["players"].append(
                {
                    **asdict(item),
                    "window_from_utc": iso_time(window["time_from"]),
                    "window_before_utc": iso_time(item.anchor_ms),
                    "kill_feed_rows": len(kills),
                    "kill_rows_in_window": len(dated),
                    "kill_rows_with_hit_history": sum(
                        isinstance(row.get("hit_history"), list) and bool(row["hit_history"])
                        for row in dated
                    ),
                    "kill_pagination_complete": complete,
                    "kill_history_retention_verified": False,
                }
            )
        target = GROUP_SIZE if bans_only else 2 * GROUP_SIZE
        summary["status"] = "pilot_finished" if len(selected) == target else "sample_short"
    except CollectionStopped as exc:
        summary["stop_reason"] = str(exc)
        raise
    finally:
        archive.summary(summary)


@asynccontextmanager
async def open_collection(
    settings: Settings,
    name: str,
    reasons: tuple[str, ...],
    *,
    use_mirror: bool,
    macos_network: bool,
    request_limit: int | None = REQUEST_LIMIT,
    enforce_daily_limit: bool = True,
) -> AsyncIterator[Collector]:
    research_dir = ROOT / ".rustapp-research"
    directory = research_dir / name
    research_dir.mkdir(mode=0o700, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    with (
        (research_dir / "collect.lock").open("a") as lock,
        (directory / "collect.lock").open("a") as archive_lock,
    ):
        try:
            flock(lock, LOCK_EX | LOCK_NB)
            flock(archive_lock, LOCK_EX | LOCK_NB)
        except BlockingIOError:
            raise CollectionStopped("Другая выгрузка RustApp уже запущена.") from None
        with (
            closing(sqlite3.connect(research_dir / "request-budget.sqlite3")) as budget_db,
            closing(sqlite3.connect(directory / "index.sqlite3")) as db,
        ):
            archive = Archive(
                directory,
                db,
                budget=RequestBudget(budget_db, enforce_daily_limit=enforce_daily_limit),
                project_id=settings.rustapp_project_id,
                reasons=reasons,
                request_limit=request_limit,
            )
            court_url = RUSTAPP_COURT_MIRROR_URL if use_mirror else RUSTAPP_BASE_URL
            async with AsyncExitStack() as stack:
                transport = None
                if macos_network:
                    transport = await stack.enter_async_context(
                        open_macos_transport(request_timeout=settings.rustapp_timeout)
                    )
                http = await stack.enter_async_context(
                    create_rustapp_http_client(settings, base_url=court_url, transport=transport)
                )
                yield Collector(RustAppClient(http), archive)


async def run(
    settings: Settings,
    name: str,
    reasons: tuple[str, ...],
    *,
    bans_only: bool,
    use_mirror: bool,
    macos_network: bool,
) -> int:
    async with open_collection(
        settings, name, reasons, use_mirror=use_mirror, macos_network=macos_network
    ) as collector:
        await collect_pilot(collector, reasons, bans_only=bans_only)
        print(f"Запросов использовано: {collector.archive.attempts}/{REQUEST_LIMIT}.")
        print(f"Результаты: {collector.archive.directory / 'summary.json'}")
    return 0


def main() -> int:
    parser = ArgumentParser(description="Пробный локальный сбор данных из панели RustApp.")
    parser.add_argument("--run", default="pilot", help="Имя сбора для запуска или продолжения.")
    parser.add_argument(
        "--cheat-reason", action="append", help="Точная причина бана. Можно указать несколько раз."
    )
    parser.add_argument("--bans-only", action="store_true", help="Собрать только группу с банами.")
    parser.add_argument(
        "--court-mirror", action="store_true", help="Запрашивать court.rustapp.win."
    )
    parser.add_argument(
        "--macos-network",
        action="store_true",
        help="Подключаться к court.rustapp.io через URLSession.",
    )
    args = parser.parse_args()
    if args.macos_network and args.court_mirror:
        parser.error("--macos-network используется с court.rustapp.io.")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", args.run):
        parser.error("--run: допустимы латинские буквы, цифры, дефис и подчёркивание.")
    reasons = tuple(
        sorted({normalize_reason(reason) for reason in args.cheat_reason or DEFAULT_REASONS})
    )
    if "" in reasons:
        parser.error("--cheat-reason не может быть пустым.")
    try:
        secret_dirs = tuple(
            path for path in (Path("/run/secrets"), ROOT / "secrets") if path.is_dir()
        )
        settings = Settings(_secrets_dir=secret_dirs)
        return asyncio.run(
            run(
                settings,
                args.run,
                reasons,
                bans_only=args.bans_only,
                use_mirror=args.court_mirror,
                macos_network=args.macos_network,
            )
        )
    except (SettingsError, ValidationError):
        print("Не удалось загрузить настройки RustApp.", file=sys.stderr)
    except (CollectionStopped, RustAppTransportError) as exc:
        print(f"Сбор остановлен. {exc}", file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
