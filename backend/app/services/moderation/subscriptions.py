import asyncio
import logging

import httpx2
from pydantic import SecretStr
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.telegram import TelegramError, get_chat
from app.models import TelegramBanNotification, TelegramSubscription

logger = logging.getLogger(__name__)


def chat_display_name(chat: dict) -> str | None:
    fields = ("first_name", "last_name") if chat.get("type") == "private" else ("title",)
    parts = (chat.get(key) for key in fields)
    name = " ".join(part.strip() for part in parts if isinstance(part, str) and part.strip())
    return name[:160] or None


async def fill_missing_subscriber_names(
    sessions: async_sessionmaker[AsyncSession], http: httpx2.AsyncClient, token: SecretStr
) -> None:
    async with sessions() as db:
        subscriptions = (
            await db.execute(
                select(TelegramSubscription.chat_id, TelegramSubscription.dashboard_id)
                .where(TelegramSubscription.display_name.is_(None))
                .order_by(TelegramSubscription.dashboard_id)
            )
        ).all()
    for chat_id, dashboard_id in subscriptions:
        try:
            chat = await get_chat(http, token, chat_id)
        except TelegramError as exc:
            if not exc.chat_unavailable:
                raise
        else:
            name = chat_display_name(chat)
            if name:
                async with sessions.begin() as db:
                    await db.execute(
                        update(TelegramSubscription)
                        .where(
                            TelegramSubscription.chat_id == chat_id,
                            TelegramSubscription.dashboard_id == dashboard_id,
                            TelegramSubscription.display_name.is_(None),
                        )
                        .values(display_name=name)
                    )
        await asyncio.sleep(1)


async def sync_subscriber_names(
    sessions: async_sessionmaker[AsyncSession], http: httpx2.AsyncClient, token: SecretStr
) -> None:
    while True:
        delay = 900
        try:
            await fill_missing_subscriber_names(sessions, http, token)
        except TelegramError as exc:
            logger.warning("Telegram: сведения о подписчиках | %s", exc)
            delay = exc.retry_after
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Telegram: ошибка сохранения имён | %s", type(exc).__name__)
            delay = 30
        await asyncio.sleep(delay)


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
        statement = insert(TelegramSubscription).values(
            chat_id=chat_id, display_name=chat_display_name(chat)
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
