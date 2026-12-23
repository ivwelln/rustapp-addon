from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx2
from pydantic import SecretStr

from app.services.moderation.patterns.autoregistration import MSK

if TYPE_CHECKING:
    from app.clients.alkad import Screenshot

InlineKeyboard = list[list[dict[str, str]]]


class TelegramError(Exception):
    def __init__(
        self, reason: str, *, retry_after: int = 30, chat_unavailable: bool = False
    ) -> None:
        super().__init__(reason)
        self.retry_after = retry_after
        self.chat_unavailable = chat_unavailable


async def request(
    http: httpx2.AsyncClient,
    token: SecretStr,
    method: str,
    *,
    files: dict[str, tuple[str, bytes, str]] | None = None,
    **payload: Any,
) -> Any:
    try:
        response = await http.post(
            f"https://api.telegram.org/bot{token.get_secret_value()}/{method}",
            **({"files": files, "data": payload} if files else {"json": payload}),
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
    description = data.get("description")
    if status == 400 and method == "editMessageText":
        if description == "Bad Request: message is not modified" or (
            isinstance(description, str)
            and description.startswith("Bad Request: message is not modified:")
        ):
            return True
        if description in (
            "Bad Request: message to edit not found", "Bad Request: message can't be edited",
        ):
            return False
    if status == 400 and method == "answerCallbackQuery" and description == (
        "Bad Request: query is too old and response timeout expired or query ID is invalid"
    ):
        return False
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
    html: bool = False,
    player_url: str | None = None,
    reply_to: int | None = None,
    keyboard: InlineKeyboard | None = None,
) -> int:
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if html:
        payload.update(parse_mode="HTML", link_preview_options={"is_disabled": True})
    if reply_to is not None:
        payload["reply_parameters"] = {"message_id": reply_to}
    if keyboard is not None:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
        payload["link_preview_options"] = {"is_disabled": True}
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


async def send_screenshots(
    http: httpx2.AsyncClient,
    token: SecretStr,
    chat_id: int,
    message_id: int,
    steam_id: str,
    images: tuple[Screenshot, ...],
) -> None:
    # The long text and its action keyboard stay on the original message.
    fields = {
        "chat_id": str(chat_id),
        "protect_content": "true",
        "disable_notification": "true",
        "reply_parameters": json.dumps({"message_id": message_id}),
    }
    files = {}
    media = []
    for i, image in enumerate(images):
        key = "photo" if len(images) == 1 else f"photo{i}"
        taken = image.taken.astimezone(MSK)
        caption = f"{i + 1}/{len(images)} · {taken:%d.%m %H:%M:%S} МСК\nALKAD · {steam_id}"
        files[key] = (f"{key}.{image.mime.split('/')[1]}", image.content, image.mime)
        media.append({"type": "photo", "media": f"attach://{key}", "caption": caption})
    if len(images) == 1:
        await request(http, token, "sendPhoto", files=files, caption=media[0]["caption"], **fields)
    elif images:
        await request(http, token, "sendMediaGroup", files=files, media=json.dumps(media), **fields)


async def edit_message(
    http: httpx2.AsyncClient,
    token: SecretStr,
    chat_id: int,
    message_id: int,
    text: str,
    keyboard: InlineKeyboard | None,
) -> bool:
    result = await request(
        http, token, "editMessageText",
        chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML",
        reply_markup={"inline_keyboard": keyboard or []},
        link_preview_options={"is_disabled": True},
    )
    return result is not False


async def answer_callback(
    http: httpx2.AsyncClient, token: SecretStr, query_id: str, alert: str | None
) -> None:
    payload: dict[str, Any] = {"callback_query_id": query_id}
    if alert:
        payload.update(text=alert, show_alert=True)
    await request(http, token, "answerCallbackQuery", **payload)


async def set_bot_commands(http: httpx2.AsyncClient, token: SecretStr) -> None:
    await request(
        http, token, "setMyCommands",
        commands=[
            {"command": "menu", "description": "Меню модерации"},
            {"command": "start", "description": "Начать работу или включить уведомления"},
            {"command": "stop", "description": "Отписаться от уведомлений"},
        ],
    )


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
    payload = {"timeout": 10, "limit": 1, "allowed_updates": ["message", "callback_query"]}
    if offset is not None:
        payload["offset"] = offset
    result = await request(http, token, "getUpdates", **payload)
    if result == []:
        return None
    if isinstance(result, list) and isinstance(result[0], dict):
        if type(result[0].get("update_id")) is int:
            return result[0]
    raise TelegramError("Некорректный ответ Telegram на getUpdates")
