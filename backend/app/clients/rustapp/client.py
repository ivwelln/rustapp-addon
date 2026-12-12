import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from http import HTTPStatus
from time import perf_counter

import httpx2
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.rustapp.exceptions import (
    RustAppHTTPError,
    RustAppRequestNotSent,
    RustAppResponseError,
    RustAppTimeoutError,
    RustAppTransportError,
)
from app.clients.rustapp.retry_after import parse_retry_after
from app.core.config import Settings
from app.crud.rustapp_alerts import queue_alert
from app.crud.rustapp_requests import account_key, pause_account, record_request

logger = logging.getLogger(__name__)

RUSTAPP_BASE_URL = httpx2.URL("https://court.rustapp.io")
RUSTAPP_CORE_URL = httpx2.URL("https://core.rustapp.io")


def _origin(url: httpx2.URL) -> tuple[str, str, int | None]:
    return url.scheme, url.host, url.port


_RUSTAPP_ORIGINS = {_origin(RUSTAPP_BASE_URL), _origin(RUSTAPP_CORE_URL)}


def create_rustapp_http_client(
    settings: Settings,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
    base_url: httpx2.URL = RUSTAPP_BASE_URL,
    request_log: async_sessionmaker[AsyncSession] | None = None,
    research: bool = False,
) -> httpx2.AsyncClient:
    if base_url not in (RUSTAPP_BASE_URL, RUSTAPP_CORE_URL):
        raise ValueError("Недопустимый адрес RustApp")

    account = account_key(settings.rustapp_access_token.get_secret_value())
    if research and request_log is None:
        raise ValueError("Для исследовательских запросов требуется бюджет в PostgreSQL")

    async def cooldown(response: httpx2.Response) -> None:
        if response.status_code == 429:
            seconds = parse_retry_after(response.headers.get("Retry-After"))
            try:
                await pause_account(request_log, account, 60 if seconds is None else seconds)
            except (OSError, SQLAlchemyError) as exc:
                logger.error("Не удалось сохранить общую паузу RustApp | %s", type(exc).__name__)

    async def record(request: httpx2.Request) -> None:
        request.extensions["rustapp_alerts"] = request_log
        if research and request.method != "GET":
            raise RustAppRequestNotSent("Исследовательскому воркеру доступно только чтение")
        try:
            await record_request(
                request_log,
                account,
                research_project=settings.rustapp_project_id if research else None,
            )
        except (SQLAlchemyError, OSError) as exc:
            raise RustAppRequestNotSent("Не удалось записать время запроса RustApp") from exc

    return httpx2.AsyncClient(
        base_url=base_url,
        headers={
            "Authorization": f"Bearer {settings.rustapp_access_token.get_secret_value()}",
            "project-id": str(settings.rustapp_project_id),
            "Accept": "application/json",
        },
        timeout=httpx2.Timeout(settings.rustapp_timeout),
        limits=httpx2.Limits(max_connections=5, max_keepalive_connections=5),
        follow_redirects=False,
        trust_env=False,
        transport=transport,
        event_hooks={"request": [record], "response": [cooldown]}
        if request_log is not None
        else None,
    )


class RustAppClient:
    def __init__(self, http: httpx2.AsyncClient) -> None:
        self._expected_origin = _origin(http.base_url)
        if self._expected_origin not in _RUSTAPP_ORIGINS or http.base_url.userinfo:
            raise ValueError("Недопустимый адрес RustApp")
        self._http = http

    async def get(
        self,
        path: str,
        *,
        params: Mapping[str, str | int | float | bool | None] | None = None,
        extensions: Mapping[str, object] | None = None,
    ) -> httpx2.Response:
        return await self._send(
            self._http.build_request("GET", path, params=params, extensions=extensions)
        )

    @asynccontextmanager
    async def checked_get(self, path: str, **kwargs) -> AsyncIterator[httpx2.Response]:
        response = await self.get(path, **kwargs)
        try:
            yield response
        except (ValueError, RustAppResponseError):
            await self.alert(
                response.request, f"HTTP {response.status_code} · неверный формат данных"
            )
            raise

    @staticmethod
    async def alert(request: httpx2.Request, problem: str, retry_after: str | None = None) -> None:
        sessions = request.extensions.get("rustapp_alerts")
        if sessions is not None:
            await queue_alert(sessions, request, problem, retry_after)

    async def put_player_ban(self, steam_id: str, body: dict) -> httpx2.Response:
        request = self._http.build_request("PUT", f"/players/{steam_id}/ban", json=body)
        return await self._send(request)

    async def _send(self, request: httpx2.Request) -> httpx2.Response:
        if _origin(request.url) != self._expected_origin or request.url.userinfo:
            raise ValueError("Запрос выходит за пределы адреса клента RustApp")

        method, path = request.method, request.url.path
        started = perf_counter()
        logger.debug("RustApp: отправка %s %s", method, path)
        try:
            response = await self._http.send(request, follow_redirects=False)
        except httpx2.TimeoutException:
            await self.alert(request, "Тайм-аут ответа")
            logger.warning(
                "RustApp: тайм-аут %s %s | %.0f мс", method, path, (perf_counter() - started) * 1000
            )
            raise RustAppTimeoutError("Истекло время ожидания ответа от RustApp") from None
        except httpx2.RequestError as exc:
            await self.alert(request, f"Ошибка соединения · {type(exc).__name__}")
            logger.warning(
                "RustApp: ошибка транспорта %s %s | %s", method, path, type(exc).__name__
            )
            raise RustAppTransportError("Не удалось выполнить запрос к RustApp") from None
        except RustAppTransportError:
            logger.warning("RustApp: запрос %s %s остановлен при записи в PostgreSQL", method, path)
            raise

        logger.log(
            logging.INFO if response.is_success else logging.WARNING,
            "RustApp: %s %s | HTTP %d | %.0f мс",
            method,
            path,
            response.status_code,
            (perf_counter() - started) * 1000,
        )
        if not response.is_success:
            code = response.status_code
            try:
                reason = HTTPStatus(code).phrase
            except ValueError:
                reason = "Нестандартный статус"
            if code == 429:
                reason = "Превышен лимит запросов"
            await self.alert(
                request, f"HTTP {code} · {reason}", response.headers.get("Retry-After")
            )
            raise RustAppHTTPError(
                response.status_code,
                retry_after=response.headers.get("Retry-after"),
            )

        return response
