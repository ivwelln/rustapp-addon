import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta

import httpx2
from pydantic import SecretStr
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.telegram import TelegramError, get_chat
from app.models import TelegramBanNotification, TelegramSubscription

logger = logging.getLogger(__name__)
PROFILE_TTL = timedelta(days=1)
PROFILE_BATCH = 50


def chat_display_name(chat: dict) -> str | None:
    fields = ("first_name", "last_name") if chat.get("type") == "private" else ("title",)
    parts = (chat.get(key) for key in fields)
    name = " ".join(part.strip() for part in parts if isinstance(part, str) and part.strip())
    return name[:160] or None


def chat_username(chat: dict) -> str | None:
    username = chat.get("username")
    if isinstance(username, str) and re.fullmatch(r"[A-Za-z0-9_]{1,32}", username):
        return username
    return None


async def refresh_subscriber_profiles(
    sessions: async_sessionmaker[AsyncSession], http: httpx2.AsyncClient, token: SecretStr
) -> None:
    subscription = TelegramSubscription
    checked = subscription.profile_checked_at
    cutoff = datetime.now(UTC) - PROFILE_TTL
    async with sessions() as db:
        rows = (
            await db.execute(
                select(subscription.chat_id, subscription.dashboard_id, checked)
                .where(or_(checked.is_(None), checked < cutoff))
                .order_by(checked.asc().nulls_first(), subscription.dashboard_id)
                .limit(PROFILE_BATCH)
            )
        ).all()
    for chat_id, dashboard_id, previous_check in rows:
        profile = {}
        try:
            chat = await get_chat(http, token, chat_id)
        except TelegramError as exc:
            if not exc.chat_unavailable:
                raise
            # Do not erase a previously known profile when Telegram cannot open the chat.
        else:
            profile["username"] = chat_username(chat)
            if name := chat_display_name(chat):
                profile["display_name"] = name
        async with sessions.begin() as db:
            await db.execute(
                update(subscription)
                .where(
                    subscription.chat_id == chat_id,
                    subscription.dashboard_id == dashboard_id,
                    checked.is_not_distinct_from(previous_check),
                )
                .values(profile_checked_at=func.now(), **profile)
            )
        await asyncio.sleep(1)


async def sync_subscriber_profiles(
    sessions: async_sessionmaker[AsyncSession], http: httpx2.AsyncClient, token: SecretStr
) -> None:
    while True:
        delay = 900
        try:
            await refresh_subscriber_profiles(sessions, http, token)
        except TelegramError as exc:
            logger.warning("Telegram: сведения о подписчиках | %s", exc)
            delay = exc.retry_after
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Telegram: ошибка сохранения профилей | %s", type(exc).__name__)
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
            chat_id=chat_id,
            display_name=chat_display_name(chat),
            username=chat_username(chat),
            profile_checked_at=func.now(),
        )
        await db.execute(
            statement.on_conflict_do_update(
                index_elements=[TelegramSubscription.chat_id],
                set_={
                    "display_name": func.coalesce(
                        statement.excluded.display_name, TelegramSubscription.display_name
                    ),
                    "username": statement.excluded.username,
                    "profile_checked_at": statement.excluded.profile_checked_at,
                },
            )
        )
        return (
            chat_id,
            "🔔 Подписка включена. Уведомления о банах и сбоях RustApp.\n"
            "Карточки K/D > 5 доступны в личном чате с ботом.\n"
            "Имя и @username (если есть) видны в списке подписчиков панели.\n\n"
            "/stop — отписаться и убрать профиль из списка.",
        )
    await unsubscribe(db, chat_id)
    return chat_id, "🔕 Подписка отключена.\n\n/start — подписаться снова."
