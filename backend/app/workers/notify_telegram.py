import asyncio
import logging

import httpx2
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.telegram import TelegramError, get_bot_username, get_update, send_message
from app.core.config import DatabaseSettings, TelegramSettings
from app.core.logging import configure_console_logging
from app.db.session import open_database_sessions
from app.services.moderation.notifications import send_next_notification
from app.services.moderation.subscriptions import handle_subscription, sync_subscriber_names

logger = logging.getLogger(__name__)
POLL_SECONDS = 3


async def listen(
    sessions: async_sessionmaker[AsyncSession], http: httpx2.AsyncClient, token: SecretStr
) -> None:
    username = None
    offset = None
    while True:
        try:
            if username is None:
                username = await get_bot_username(http, token)
            update = await get_update(http, token, offset)
            if update is None:
                offset = None
                continue
            async with sessions.begin() as db:
                reply = await handle_subscription(db, update, username)
            offset = update["update_id"] + 1
            if reply is not None:
                await send_message(http, token, *reply)
        except TelegramError as exc:
            if not exc.chat_unavailable:
                logger.warning(
                    "Telegram: обработка команд | %s, повтор через %d с", exc, exc.retry_after
                )
                await asyncio.sleep(exc.retry_after)


async def dispatch(
    sessions: async_sessionmaker[AsyncSession], http: httpx2.AsyncClient, token: SecretStr
) -> None:
    while True:
        try:
            sent = await send_next_notification(sessions, http, token)
        except TelegramError as exc:
            logger.warning("Telegram: отправка | %s, повтор через %d с", exc, exc.retry_after)
            await asyncio.sleep(exc.retry_after)
            continue
        if sent is not None:
            logger.info("Telegram: уведомление отправлено | решение=%d сообщение=%d", *sent)
        await asyncio.sleep(1 if sent is not None else POLL_SECONDS)


async def run() -> None:
    token = TelegramSettings().telegram_bot_token
    if token is None:
        raise SystemExit("Для Telegram нужен секрет app_telegram_bot_token")

    async with (
        open_database_sessions(DatabaseSettings()) as sessions,
        httpx2.AsyncClient(timeout=15) as poll_http,
        httpx2.AsyncClient(timeout=5) as send_http,
        asyncio.TaskGroup() as tasks,
    ):
        logger.info("Telegram: подписки и отправка уведомлений об автобанах запущены")
        tasks.create_task(listen(sessions, poll_http, token))
        tasks.create_task(dispatch(sessions, send_http, token))
        tasks.create_task(sync_subscriber_names(sessions, send_http, token))


if __name__ == "__main__":
    configure_console_logging()
    asyncio.run(run())
