"""Read existing ALKAD screenshots only. Never request a new capture."""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote

import httpx2
from pydantic import SecretStr

from app.clients.rustapp.moderation import is_player
from app.core.config import TelegramSettings

logger = logging.getLogger(__name__)
PANEL = "panel.alkad.org"
MAX_SCREENSHOTS = 6
MAX_IMAGE_BYTES = 5 * 1024 * 1024
FETCH_SECONDS = 5
SESSION_CHECK_SECONDS = 15 * 60
AUTH_ERRORS = (401, 403, 419)


@dataclass
class SessionFailure:
    status: int
    notified: bool = False
    retry_at: float = 0.0


@dataclass(frozen=True)
class Screenshot:
    taken: datetime
    mime: str
    content: bytes = field(repr=False)


async def bounded(response: httpx2.Response, limit: int) -> bytes:
    response.raise_for_status()
    if int(response.headers.get("content-length", "0")) > limit:
        raise ValueError("oversize")
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > limit:
            raise ValueError("oversize")
        body.extend(chunk)
    return bytes(body)


def history_items(payload: object) -> tuple[int, list]:
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        raise ValueError("batch")
    result = next((r for r in results if isinstance(r, dict) and r.get("id") == "0"), {})
    status = result.get("status")
    if type(status) is int and status != 200:
        return status, []
    data = result.get("data")
    if (
        result.get("status") != 200
        or not isinstance(data, dict)
        or not isinstance(data.get("items"), list)
    ):
        raise ValueError("history")
    return 200, data["items"]


def history(items: list, sid: str, host: str) -> list[tuple[datetime, httpx2.URL]]:
    now = datetime.now(UTC)
    selected = []
    for item in items:
        if not isinstance(item, dict) or str(item.get("steam_id")) != sid:
            continue
        try:
            taken = datetime.fromisoformat(item["created_at"])
            if taken.tzinfo is None or not now - timedelta(days=1) <= taken <= now:
                continue
            url = httpx2.URL(item["url"])
            if (
                url.scheme != "https"
                or url.host not in (PANEL, host)
                or not url.host
                or url.userinfo
                or url.port is not None
                or url.fragment
            ):
                logger.warning(
                    "ALKAD: источник изображения не разрешён, проверьте APP_ALKAD_IMAGE_HOST"
                )
                continue
            selected.append((taken.astimezone(UTC), url))
        except (ValueError, KeyError, TypeError, OverflowError, httpx2.InvalidURL):
            continue
    selected.sort(key=lambda pair: pair[0], reverse=True)
    unique = {}
    for taken, url in selected:
        unique.setdefault(url, taken)
        if len(unique) == MAX_SCREENSHOTS:
            break
    return [(taken, url) for url, taken in unique.items()]


async def download(
    http: httpx2.AsyncClient, taken: datetime, url: httpx2.URL, deadline: float
) -> Screenshot | None:
    # Reserve part of the shared budget for a single retry on a stalled connection.
    loop = asyncio.get_running_loop()
    first = loop.time() + max(0, deadline - loop.time()) / 2
    for attempt_deadline in (first, deadline):
        if loop.time() >= deadline:
            break
        try:
            async with asyncio.timeout_at(attempt_deadline):
                # A fresh request never carries panel credentials or follows redirects.
                response = await http.send(
                    httpx2.Request("GET", url), stream=True, follow_redirects=False
                )
                try:
                    raw = await bounded(response, MAX_IMAGE_BYTES)
                finally:
                    await response.aclose()
        except (httpx2.TimeoutException, TimeoutError):
            continue
        except (httpx2.HTTPError, httpx2.InvalidURL, ValueError):
            break
        if raw.startswith(b"\xff\xd8\xff"):
            return Screenshot(taken, "image/jpeg", raw)
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return Screenshot(taken, "image/png", raw)
        if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
            return Screenshot(taken, "image/webp", raw)
        break
    logger.warning("ALKAD: изображение пропущено")
    return None


@dataclass(frozen=True)
class PanelSession:
    session: SecretStr
    xsrf: SecretStr

    @classmethod
    def parse(cls, raw: str) -> "PanelSession | None":
        parts = re.split(r"[;\n]", raw)
        if len(parts) != 2:
            return None
        cookies = {}
        for part in parts:
            name, _, value = part.strip().partition("=")
            if not re.fullmatch(r"[A-Za-z0-9._%+/=-]+", value):
                return None
            cookies[name] = SecretStr(value)
        if cookies.keys() != {"pterodactyl_session", "XSRF-TOKEN"}:
            return None
        if not re.fullmatch(
            r"[A-Za-z0-9._+/=-]+", unquote(cookies["XSRF-TOKEN"].get_secret_value())
        ):
            return None
        return cls(cookies["pterodactyl_session"], cookies["XSRF-TOKEN"])

    def headers(self) -> dict[str, str]:
        session, xsrf = self.session.get_secret_value(), self.xsrf.get_secret_value()
        return {
            "Cookie": f"pterodactyl_session={session}; XSRF-TOKEN={xsrf}",
            "X-XSRF-TOKEN": unquote(xsrf),
            "X-Requested-With": "XMLHttpRequest",
            "Origin": f"https://{PANEL}",
            "Referer": f"https://{PANEL}/",
        }

    def rotated(self, response: httpx2.Response) -> "PanelSession":
        # Only trust replacements from the authenticated batch response, not image hosts.
        values = {cookie.name: cookie.value for cookie in response.cookies.jar}
        session = values.get("pterodactyl_session", self.session.get_secret_value())
        xsrf = values.get("XSRF-TOKEN", self.xsrf.get_secret_value())
        return self.parse(f"pterodactyl_session={session}; XSRF-TOKEN={xsrf}") or self


class Alkad:
    def __init__(
        self, http: httpx2.AsyncClient, token: SecretStr | PanelSession, settings: TelegramSettings
    ):
        self.http = http
        self.token = token
        self.project = settings.rustapp_project_id
        self.server = settings.moderation_server_id
        server = settings.alkad_server_uuid
        self.endpoint = f"https://{PANEL}/api/client/servers/{server}/screen/batch"
        self.host = settings.alkad_image_host.strip().lower()
        self.owner = settings.alkad_owner_chat_id
        self.failure: SessionFailure | None = None
        self.next_check = 0.0
        self.cooldown = 0.0
        self.cache: dict[str, tuple[Screenshot, ...]] = {}

    @classmethod
    def configured(cls, http: httpx2.AsyncClient, settings: TelegramSettings) -> "Alkad | None":
        key = settings.alkad_access_token
        if not settings.alkad_server_uuid or not key:
            return None
        raw = key.get_secret_value().strip()
        session = PanelSession.parse(raw)
        if session is not None:
            return cls(http, session, settings)
        if (
            not raw
            or raw.startswith("eyJ")
            or not raw.isascii()
            or not raw.isprintable()
            or " " in raw
            or ";" in raw
            or "=" in raw
        ):
            logger.warning("ALKAD: нужен API-ключ или пара pterodactyl_session и XSRF-TOKEN")
            return None
        return cls(http, SecretStr(raw), settings)

    def _rejected(self, status: int, delay: int = 0) -> None:
        if status in AUTH_ERRORS:
            if self.failure is None:
                self.failure = SessionFailure(status)
            delay = max(delay, 300)
        self.cooldown = asyncio.get_running_loop().time() + max(delay, 60)
        logger.warning("ALKAD: история недоступна, статус %d", status)

    async def check_session(self) -> None:
        # Ordinary history requests already verify both the cookie and the CSRF token.
        now = asyncio.get_running_loop().time()
        if self.owner and now >= max(self.cooldown, self.next_check):
            await self._history("history/screenshots?", now + FETCH_SECONDS)

    async def _history(self, path: str, deadline: float) -> list | None:
        loop = asyncio.get_running_loop()
        self.next_check = loop.time() + SESSION_CHECK_SECONDS
        try:
            async with asyncio.timeout_at(deadline):
                headers = (
                    self.token.headers()
                    if isinstance(self.token, PanelSession)
                    else {"Authorization": f"Bearer {self.token.get_secret_value()}"}
                )
                async with self.http.stream(
                    "POST",
                    self.endpoint,
                    follow_redirects=False,
                    headers={"Accept": "application/json", **headers},
                    json={"requests": [{"id": "0", "path": path}]},
                ) as response:
                    if response.is_redirect and "/login" in response.headers.get("location", ""):
                        self._rejected(401)
                        return None
                    payload = json.loads(await bounded(response, 1024 * 1024))
                    status, items = history_items(payload)
                    if status != 200:
                        self._rejected(status)
                        return None
                    if isinstance(self.token, PanelSession):
                        self.token = self.token.rotated(response)
                    self.failure = None
                    return items
        except httpx2.HTTPStatusError as exc:
            status = exc.response.status_code
            retry = exc.response.headers.get("retry-after", "")
            delay = int(retry) if retry.isdecimal() and len(retry) < 7 else 0
            self._rejected(status, delay)
            return None
        except (
            httpx2.HTTPError,
            httpx2.InvalidURL,
            TimeoutError,
            ValueError,
            RecursionError,
        ) as exc:
            self.cooldown = loop.time() + 30
            self.next_check = loop.time() + 60
            logger.warning("ALKAD: история недоступна (%s)", type(exc).__name__)
            return None

    async def screenshots(self, sid: str, *, refresh: bool = False) -> tuple[Screenshot, ...]:
        loop = asyncio.get_running_loop()
        if not is_player(sid) or loop.time() < self.cooldown:
            return ()
        if not refresh and sid in self.cache:
            return self.cache[sid]
        # One short-lived entry for consecutive recipients of the same card.
        self.cache.clear()
        deadline = loop.time() + FETCH_SECONDS
        items = await self._history(f"history/screenshots?steam_id={sid}", deadline)
        if items is None:
            return ()
        links = history(items, sid, self.host)
        # A single slow download must not discard the rest of the album.
        images = await asyncio.gather(
            *(download(self.http, at, url, deadline) for at, url in links)
        )
        self.cache = {sid: tuple(img for img in images if img)}
        loop.call_later(30, self.cache.clear)
        return self.cache[sid]
