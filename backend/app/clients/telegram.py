from typing import Any

import httpx2
from pydantic import SecretStr


class TelegramError(Exception):
    def __init__(
        self, reason: str, *, retry_after: int = 30, chat_unavailable: bool = False
    ) -> None:
        super().__init__(reason)
        self.retry_after = retry_after
        self.chat_unavailable = chat_unavailable


async def request(http: httpx2.AsyncClient, token: SecretStr, method: str, **payload: Any) -> Any:
    try:
        response = await http.post(
            f"https://api.telegram.org/bot{token.get_secret_value()}/{method}",
            json=payload,
        )
    except httpx2.RequestError as exc:
        # HTTP exceptions can contain the token in the request URL.
        raise TelegramError(type(exc).__name__) from None

    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        data = {}
    if response.is_success and data.get("ok") is True and "result" in data:
        return data["result"]

    parameters = data.get("parameters")
    retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
    delay = max(30, retry_after) if type(retry_after) is int else 30
    status = response.status_code
    reason = "Некорректный ответ Telegram" if response.is_success else f"HTTP {status}"
    unavailable = method in {"sendMessage", "getChat"} and (
        status == 403
        or (
            status == 400
            and (
                data.get("description") == "Bad Request: chat not found"
                or (isinstance(parameters, dict) and "migrate_to_chat_id" in parameters)
            )
        )
    )
    raise TelegramError(reason, retry_after=delay, chat_unavailable=unavailable)


async def send_message(
    http: httpx2.AsyncClient,
    token: SecretStr,
    chat_id: int,
    text: str,
    *,
    player_url: str | None = None,
) -> int:
    payload = {"chat_id": chat_id, "text": text}
    if player_url is not None:
        payload.update(
            parse_mode="HTML",
            link_preview_options={"is_disabled": True},
            reply_markup={"inline_keyboard": [[{"text": "Открыть в RustApp", "url": player_url}]]},
        )
    result = await request(http, token, "sendMessage", **payload)
    if isinstance(result, dict) and type(result.get("message_id")) is int:
        return result["message_id"]
    raise TelegramError("Некорректный ответ Telegram")


async def get_bot_username(http: httpx2.AsyncClient, token: SecretStr) -> str:
    result = await request(http, token, "getMe")
    if isinstance(result, dict) and isinstance(result.get("username"), str):
        return result["username"].casefold()
    raise TelegramError("Некорректный ответ Telegram на getMe")


async def get_chat(http: httpx2.AsyncClient, token: SecretStr, chat_id: int) -> dict:
    result = await request(http, token, "getChat", chat_id=chat_id)
    if isinstance(result, dict) and result.get("id") == chat_id:
        return result
    raise TelegramError("Некорректный ответ Telegram на getChat")


async def get_update(http: httpx2.AsyncClient, token: SecretStr, offset: int | None) -> dict | None:
    payload = {"timeout": 10, "limit": 1, "allowed_updates": ["message"]}
    if offset is not None:
        payload["offset"] = offset
    result = await request(http, token, "getUpdates", **payload)
    if result == []:
        return None
    if isinstance(result, list) and isinstance(result[0], dict):
        if type(result[0].get("update_id")) is int:
            return result[0]
    raise TelegramError("Некорректный ответ Telegram на getUpdates")
