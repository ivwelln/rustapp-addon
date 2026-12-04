from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import TelegramBanNotification, TelegramSubscription


async def unsubscribe(db: AsyncSession, chat_id: int) -> None:
    await db.execute(delete(TelegramSubscription).where(TelegramSubscription.chat_id == chat_id))
    await db.execute(
        delete(TelegramBanNotification).where(
            TelegramBanNotification.chat_id == chat_id,
            TelegramBanNotification.message_id.is_(None),
            TelegramBanNotification.subscription_at.is_not(None),
        )
    )


async def handle_subscription(
    db: AsyncSession, update: dict, bot_username: str
) -> tuple[int, str] | None:
    message = update.get("message", {})
    text = message.get("text") or ""
    words = text.split(maxsplit=1)
    if not words or not words[0].startswith("/"):
        return None
    command, _, username = words[0].partition("@")
    if command not in {"/start", "/stop"}:
        return None

    chat = message["chat"]
    if chat["type"] not in {"private", "group", "supergroup"}:
        return None
    if username.casefold() != bot_username and (username or chat["type"] != "private"):
        return None
    chat_id = chat["id"]
    if command == "/start":
        name = (
            " ".join(part for key in ("first_name", "last_name") if (part := chat.get(key)))
            if chat["type"] == "private"
            else chat.get("title")
        )
        statement = insert(TelegramSubscription).values(
            chat_id=chat_id, display_name=name[:160] if name else None
        )
        await db.execute(
            statement.on_conflict_do_update(
                index_elements=[TelegramSubscription.chat_id],
                set_={"display_name": statement.excluded.display_name},
                where=statement.excluded.display_name.is_not(None),
            )
        )
        return (
            chat_id,
            "🔔 Подписка включена. Сюда будут приходить новые автобаны.\n\n/stop — отписаться.",
        )
    await unsubscribe(db, chat_id)
    return chat_id, "🔕 Подписка отключена.\n\n/start — подписаться снова."
