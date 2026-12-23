"""Read existing ALKAD screenshots only. Never request a new capture."""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx2
from pydantic import SecretStr

from app.clients.rustapp.moderation import is_player
from app.core.config import TelegramSettings

logger = logging.getLogger(__name__)
PANEL = "panel.alkad.org"
MAX_SCREENSHOTS = 6
MAX_IMAGE_BYTES = 5 * 1024 * 1024
FETCH_SECONDS = 5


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


def history(payload: object, sid: str, host: str) -> list[tuple[datetime, httpx2.URL]]:
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        raise ValueError("batch")
    result = next((r for r in results if isinstance(r, dict) and r.get("id") == "0"), {})
    data = result.get("data")
    if (
        result.get("status") != 200
        or not isinstance(data, dict)
        or not isinstance(data.get("items"), list)
    ):
        raise ValueError("history")
    now = datetime.now(UTC)
    selected = []
    for item in data["items"]:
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


async def download(http: httpx2.AsyncClient, taken: datetime, url: httpx2.URL) -> Screenshot | None:
    # Construct a fresh request: no panel Authorization header, cookies or redirects to a CDN.
    try:
        response = await http.send(httpx2.Request("GET", url), stream=True, follow_redirects=False)
        try:
            raw = await bounded(response, MAX_IMAGE_BYTES)
        finally:
            await response.aclose()
        if raw.startswith(b"\xff\xd8\xff"):
            return Screenshot(taken, "image/jpeg", raw)
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return Screenshot(taken, "image/png", raw)
        if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
            return Screenshot(taken, "image/webp", raw)
    except (httpx2.HTTPError, httpx2.InvalidURL, ValueError):
        pass
    logger.warning("ALKAD: изображение пропущено")
    return None


class Alkad:
    def __init__(self, http: httpx2.AsyncClient, token: SecretStr, settings: TelegramSettings):
        self.http = http
        self.token = token
        self.project = settings.rustapp_project_id
        self.server = settings.moderation_server_id
        server = settings.alkad_server_uuid
        self.endpoint = f"https://{PANEL}/api/client/servers/{server}/screen/batch"
        self.host = settings.alkad_image_host.strip().lower()
        self.cooldown = 0.0
        self.cache: dict[str, tuple[Screenshot, ...]] = {}

    @classmethod
    def configured(cls, http: httpx2.AsyncClient, settings: TelegramSettings) -> "Alkad | None":
        key = settings.alkad_access_token
        if not settings.alkad_server_uuid or not key:
            return None
        raw = key.get_secret_value().strip()
        if (
            not raw
            or raw.startswith("eyJ")
            or not raw.isascii()
            or not raw.isprintable()
            or " " in raw
            or ";" in raw
            or "pterodactyl_session=" in raw
        ):
            logger.warning("ALKAD: нужен клиентский API-ключ панели, не WebSocket JWT или cookie")
            return None
        return cls(http, SecretStr(raw), settings)

    async def screenshots(self, sid: str) -> tuple[Screenshot, ...]:
        loop = asyncio.get_running_loop()
        if not is_player(sid) or loop.time() < self.cooldown:
            return ()
        if sid in self.cache:
            return self.cache[sid]
        # One short-lived entry for consecutive recipients of the same card.
        self.cache.clear()
        try:
            async with asyncio.timeout(FETCH_SECONDS):
                async with self.http.stream(
                    "POST",
                    self.endpoint,
                    follow_redirects=False,
                    headers={
                        "Accept": "application/json",
                        "Authorization": f"Bearer {self.token.get_secret_value()}",
                    },
                    json={"requests": [{"id": "0", "path": f"history/screenshots?steam_id={sid}"}]},
                ) as response:
                    payload = json.loads(await bounded(response, 1024 * 1024))
                links = history(payload, sid, self.host)
                images = await asyncio.gather(*(download(self.http, at, url) for at, url in links))
        except httpx2.HTTPStatusError as exc:
            status = exc.response.status_code
            retry = exc.response.headers.get("retry-after", "")
            delay = int(retry) if retry.isdecimal() and len(retry) < 7 else 0
            self.cooldown = loop.time() + max(delay, 300 if status in (401, 403) else 60)
            logger.warning("ALKAD: история недоступна, HTTP %d", status)
            return ()
        except (
            httpx2.HTTPError,
            httpx2.InvalidURL,
            TimeoutError,
            ValueError,
            RecursionError,
        ) as exc:
            self.cooldown = loop.time() + 30
            logger.warning("ALKAD: история недоступна (%s)", type(exc).__name__)
            return ()
        self.cache = {sid: tuple(img for img in images if img)}
        loop.call_later(30, self.cache.clear)
        return self.cache[sid]
