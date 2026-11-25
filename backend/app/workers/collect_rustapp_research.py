"""Resume detailed collection for the saved ban and online cohorts."""

import asyncio
import json
import sys
from argparse import ArgumentParser
from datetime import datetime
from itertools import batched, zip_longest
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from pydantic_settings import SettingsError

from app.clients.rustapp.exceptions import RustAppTransportError
from app.core.config import Settings
from app.workers.collect_rustapp_pilot import (
    DAY_MS,
    ROOT,
    CollectionHTTPStopped,
    CollectionStopped,
    Collector,
    Params,
    Record,
    iso_time,
    open_collection,
    timestamp,
    write_local,
)

RUN_NAME = "cheat-100-online-163"
HISTORY_DAYS = 30
CORE_SOURCES = ("kill-feed", "details", "session-history", "stats")
EXTRA_SOURCES = ("checks", "reports")
PAGINATED_SOURCES = ("kill-feed", "session-history", "reports")
PAGES_PER_SOURCE = 1
MOSCOW = ZoneInfo("Europe/Moscow")


def build_cases(snapshot: Record) -> list[Record]:
    bans = [
        {
            "key": f"ban:{row['id']}",
            "group": "ban",
            "steam_id": row["steam_id"],
            "cutoff_ms": row["created_at"],
        }
        for row in snapshot["bans"]
    ]
    banned = {row["steam_id"] for row in bans}
    online = [
        {
            "key": f"online:{row['steam_id']}",
            "group": "online_unverified",
            "steam_id": row["steam_id"],
            "cutoff_ms": snapshot["online_start_ms"],
            "last_no_license": row.get("last_no_license"),
            "also_in_bans": row["steam_id"] in banned,
        }
        for row in snapshot["online"]
    ]
    return [row for pair in zip_longest(bans, online) for row in pair if row is not None]


def belongs_to_player(record: Record, field: str, steam_id: str) -> bool:
    party = record.get(field)
    return isinstance(party, dict) and party.get("steam_id") == steam_id


async def fetch_ban_profiles(collector: Collector, snapshot: Record) -> int:
    steam_ids = sorted({row["steam_id"] for row in snapshot["bans"]})
    found = set()
    for batch in batched(steam_ids, 50):
        rows, _ = await collector.pages(
            "/players/browse-full",
            size=len(batch),
            params={"steam_ids[]": list(batch), "offline": True, "sort": "created_at"},
            max_pages=1,
        )
        ids = {row.get("steam_id") for row in rows}
        if not ids.issubset(batch):
            raise CollectionStopped("RustApp вернул профили вне списка выбранных аккаунтов.")
        found.update(ids)
    return len(found)


def retain_check_total(data: Record) -> Record:
    total = data.get("total")
    return {"total": total if type(total) is int and total >= 0 else None}


async def get_check_count(collector: Collector, path: str) -> Record:
    archive = collector.archive
    cached = archive.db.execute(
        "SELECT key FROM responses WHERE path = ? AND params = ?",
        (path, '{"limit":20,"page":0}'),
    ).fetchone()
    if cached and (raw := archive.raw / f"{cached[0]}.json").is_file():
        total = retain_check_total(json.loads(raw.read_bytes()))["total"]
        if total is not None:
            return {"state": "complete", "total_checks": total}
    response = await collector.get(path, page=0, limit=1, retain=retain_check_total)
    total = retain_check_total(response)["total"]
    return {
        "state": "complete" if total is not None else "unavailable",
        "total_checks": total,
    }


async def collect_source(collector: Collector, case: Record, source: str) -> Record:
    steam_id = case["steam_id"]
    path = f"/players/{steam_id}/{source}"
    if source == "checks":
        return await get_check_count(collector, path)
    upper = case["cutoff_ms"]
    lower = upper - HISTORY_DAYS * DAY_MS
    window: Params = {"time_from": lower, "time_to": upper - 1}
    if source == "details":
        response = await collector.get(path)
        profile = response.get("player")
        if not isinstance(profile, dict) or profile.get("steam_id") != steam_id:
            raise CollectionStopped("RustApp вернул профиль другого игрока.")
        return {"state": "complete"}
    if source == "stats":
        await collector.get(path, **window)
        return {"state": "complete"}
    if source == "kill-feed":
        rows, complete = await collector.pages(
            path, size=25, params=window, max_pages=PAGES_PER_SOURCE
        )
        before = [
            row
            for row in rows
            if (event_time := timestamp(row.get("created_at"))) is not None
            and lower <= event_time < upper
        ]
        kills = [row for row in before if belongs_to_player(row, "initiator", steam_id)]
        return {
            "state": "complete",
            "pages_used": PAGES_PER_SOURCE,
            "reached_end": complete,
            "feed_rows": len(rows),
            "in_window": len(before),
            "kills": len(kills),
            "kills_with_hit_history": sum(bool(row.get("hit_history")) for row in kills),
            "hit_entries_in_kills": sum(
                len(row["hit_history"]) for row in kills if isinstance(row.get("hit_history"), list)
            ),
        }

    params: Params = {"variant": "received"} if source == "reports" else {}
    rows, complete = await collector.pages(path, size=20, params=params, max_pages=PAGES_PER_SOURCE)
    result = {
        "state": "complete",
        "pages_used": PAGES_PER_SOURCE,
        "reached_end": complete,
        "rows": len(rows),
    }
    if source == "session-history":
        sessions = [
            row
            for row in rows
            if (start := timestamp(row.get("connected_at"))) is not None and lower <= start <= upper
        ]
        if case["group"] == "online_unverified":
            sessions = [row for row in sessions if row.get("server_id") == 163]
        nearest = max(sessions, key=lambda row: row["connected_at"], default={})
        result["is_license_nearest_session"] = nearest.get("is_license")
    return result


async def collect_research(collector: Collector) -> None:
    archive = collector.archive
    snapshot = json.loads((archive.directory / "cohorts.json").read_bytes())
    if snapshot["project_id"] != archive.project_id or snapshot["server_id"] != 163:
        raise CollectionStopped("Снимок относится к другому проекту или серверу.")
    cases = build_cases(snapshot)
    summary_path = archive.directory / "summary.json"
    summary = (
        json.loads(summary_path.read_bytes())
        if summary_path.is_file()
        else {
            "server_id": snapshot["server_id"],
            "online_snapshot_utc": iso_time(snapshot["online_start_ms"]),
            "ban_cutoff_utc": iso_time(snapshot["ban_cutoff_ms"]),
            "history_days": HISTORY_DAYS,
            "cases": {},
        }
    )
    summary["status"] = "in_progress"
    summary["pages_per_paginated_source"] = PAGES_PER_SOURCE
    summary.pop("stop_reason", None)
    for entry in summary["cases"].values():
        entry["sources"].pop("team-history", None)
    try:
        if "batch_ban_profiles" not in summary:
            summary["batch_ban_profiles"] = await fetch_ban_profiles(collector, snapshot)
            archive.summary(summary)
        for sources in (CORE_SOURCES, EXTRA_SOURCES):
            for case in cases:
                entry = summary["cases"].setdefault(case["key"], {**case, "sources": {}})
                for source in sources:
                    previous = entry["sources"].get(source)
                    if previous is not None:
                        if source == "checks":
                            up_to_date = "total_checks" in previous
                        else:
                            up_to_date = (
                                source not in PAGINATED_SOURCES
                                or previous.get("pages_used") == PAGES_PER_SOURCE
                            )
                        if up_to_date or previous.get("state") == "unavailable":
                            continue
                    try:
                        result = await collect_source(collector, case, source)
                    except CollectionHTTPStopped as exc:
                        if exc.status_code not in (400, 404, 422):
                            raise
                        result = {"state": "unavailable", "http_status": exc.status_code}
                    entry["sources"][source] = result
                    archive.summary(summary)
        gaps = any(
            source["state"] != "complete"
            for case in summary["cases"].values()
            for source in case["sources"].values()
        )
        summary["status"] = "finished_with_gaps" if gaps else "finished"
    except CollectionStopped as exc:
        summary["status"] = "paused"
        summary["stop_reason"] = str(exc)
        raise
    finally:
        archive.summary(summary)
        export_report(archive.directory)


def moscow_time(value: int) -> str:
    return datetime.fromtimestamp(value / 1000, MOSCOW).strftime("%d.%m.%Y %H:%M:%S")


def export_report(directory: Path) -> Path:
    snapshot = json.loads((directory / "cohorts.json").read_bytes())
    summary_file = directory / "summary.json"
    summary = json.loads(summary_file.read_bytes()) if summary_file.is_file() else {"cases": {}}
    cases = summary["cases"]
    lines = [
        "# Выгрузка RustApp",
        "",
        f"Сервер онлайн-снимка **{snapshot['server_id']}**. "
        f"Начало снимка **{moscow_time(snapshot['online_start_ms'])} МСК**.",
        "",
        "Исходные ответы лежат в raw/, запросы и время получения индексированы в index.sqlite3. "
        "Состав групп зафиксирован в cohorts.json. Онлайн-группа служит контролем с "
        "непроверенным статусом.",
        "",
        f"Окно для запроса боевых данных — до {HISTORY_DAYS} дней до бана или онлайн-снимка. "
        "Для каждого игрока учитывается только первая, самая свежая страница каждого "
        "раздела с пагинацией. Из подсчёта убийств исключаются события после границы.",
        "",
        "Для новых запросов проверок сохраняется только общее число на момент запроса. "
        "У забанированных оно может включать проверки после даты бана.",
        "",
        f"Попыток запроса в этой выгрузке — **{summary.get('requests_used', 0)}**.",
    ]
    if reason := summary.get("stop_reason"):
        lines.extend(("", reason))

    for group, heading in (("ban", "Баны с причиной «чит»"), ("online_unverified", "Онлайн")):
        group_cases = [case for case in build_cases(snapshot) if case["group"] == group]
        if group == "ban":
            lines.extend(
                ("", f"Пакетных профилей найдено — **{summary.get('batch_ban_profiles', 0)}**.")
            )
        lines.extend(
            [
                "",
                f"## {heading} — {len(group_cases)}",
                "",
                "«—» означает, что результат ещё не готов.",
                "",
                "| SteamID | Граница (МСК) | Профиль | Сессии | Статистика | "
                "Убийства игрока | С боевым логом | Проверок | Жалобы |",
                "|---|---|---|---|---|---:|---:|---:|---|",
            ]
        )
        for case in group_cases:
            sources = cases.get(case["key"], {}).get("sources", {})
            combat = sources.get("kill-feed", {})
            if combat.get("pages_used") != PAGES_PER_SOURCE:
                combat = {}
            labels = {"complete": "есть", "incomplete": "частично", "unavailable": "недоступно"}
            details, sessions, stats = (
                labels.get(sources.get(source, {}).get("state"), "—")
                for source in ("details", "session-history", "stats")
            )
            checks = sources.get("checks", {}).get("total_checks")
            reports = labels.get(sources.get("reports", {}).get("state"), "—")
            lines.append(
                f"| {case['steam_id']} | {moscow_time(case['cutoff_ms'])} | {details} | "
                f"{sessions} | {stats} | {combat.get('kills', '—')} | "
                f"{combat.get('kills_with_hit_history', '—')} | "
                f"{checks if checks is not None else '—'} | {reports} |"
            )
    target = directory / "report.md"
    write_local(target, ("\n".join(lines) + "\n").encode())
    return target


async def run(*, no_daily_limit: bool = False) -> None:
    settings = Settings(_secrets_dir=ROOT / "secrets")
    async with open_collection(
        settings,
        RUN_NAME,
        ("чит",),
        use_mirror=False,
        macos_network=True,
        request_limit=None,
        enforce_daily_limit=not no_daily_limit,
    ) as collector:
        await collect_research(collector)


def main() -> int:
    parser = ArgumentParser(description="Продолжить выгрузку подробных данных с панели RustApp.")
    parser.add_argument("--report", action="store_true", help="Обновить отчёт из локальных файлов.")
    parser.add_argument(
        "--no-daily-limit",
        action="store_true",
        help="Снять предел запросов за 24 часа для этой выгрузки.",
    )
    args = parser.parse_args()
    try:
        if args.report:
            print(export_report(ROOT / ".rustapp-research" / RUN_NAME))
        else:
            asyncio.run(run(no_daily_limit=args.no_daily_limit))
    except (CollectionStopped, RustAppTransportError) as exc:
        print(f"Сбор приостановлен. {exc}", file=sys.stderr)
        return 1
    except (SettingsError, ValidationError):
        print("Не удалось загрузить настройки RustApp.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
