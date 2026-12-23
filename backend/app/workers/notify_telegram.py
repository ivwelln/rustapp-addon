import asyncio
import logging

import httpx2
from pydantic import SecretStr
from sqlalchemy import delete, func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.alkad import Alkad
from app.clients.telegram import (
    TelegramError,
    answer_callback,
    edit_message,
    get_bot_username,
    get_update,
    request,
    send_message,
    set_bot_commands,
)
from app.core.config import DatabaseSettings, TelegramSettings
from app.core.logging import configure_console_logging
from app.db.session import open_database_sessions
from app.models.moderation import TelegramActivationLimit
from app.services.moderation.kd_alerts import ScreenshotRefreshes, send_next_card
from app.services.moderation.notifications import send_next_alert, send_next_notification
from app.services.moderation.registration_alerts import send_next_batch
from app.services.moderation.subscriptions import sync_subscriber_profiles
from app.services.moderation.telegram_menu import Reply, route_update
from app.services.moderation.telegram_throttle import UpdateThrottle

logger = logging.getLogger(__name__)
POLL_SECONDS = 3


async def publish_reply(http: httpx2.AsyncClient, token: SecretStr, reply: Reply) -> None:
    if reply.query_id is not None:
        await answer_callback(http, token, reply.query_id, reply.alert)
    if reply.chat_id is None or reply.view is None:
        return
    view = reply.view
    if reply.message_id is not None and await edit_message(
        http, token, reply.chat_id, reply.message_id, view.text, view.keyboard
    ):
        return
    await send_message(http, token, reply.chat_id, view.text, keyboard=view.keyboard, html=True)


async def register_commands(http: httpx2.AsyncClient, token: SecretStr) -> None:
    try:
        await set_bot_commands(http, token)
    except TelegramError as exc:
        logger.warning("Telegram: не удалось обновить список команд | %s", exc)


async def listen(
    sessions: async_sessionmaker[AsyncSession],
    http: httpx2.AsyncClient,
    token: SecretStr,
    settings: TelegramSettings,
    refreshes: ScreenshotRefreshes | None = None,
) -> None:
    throttle = UpdateThrottle()
    username = None
    offset = None
    while True:
        try:
            if username is None:
                username = await get_bot_username(http, token)
            update = await get_update(http, token, offset)
            if update is None:
                continue
            if not throttle.allow(update):
                offset = update["update_id"] + 1
                continue
            async with sessions.begin() as db:
                reply = await route_update(db, update, username, settings, refreshes)
            offset = update["update_id"] + 1
            if reply is not None:
                message = update.get("message") or {}
                if reply.remove_key and reply.chat_id and message.get("message_id"):
                    try:
                        await request(
                            http,
                            token,
                            "deleteMessage",
                            chat_id=reply.chat_id,
                            message_id=message["message_id"],
                        )
                    except TelegramError:
                        pass  # Telegram may not let us delete the original invitation.
                await publish_reply(http, token, reply)
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Telegram: база недоступна | %s", type(exc).__name__)
            await asyncio.sleep(5)
        except TelegramError as exc:
            if not exc.chat_unavailable:
                logger.warning(
                    "Telegram: обработка команд | %s, повтор через %d с", exc, exc.retry_after
                )
                await asyncio.sleep(exc.retry_after)


async def notify_alkad_owner(http: httpx2.AsyncClient, token: SecretStr, alkad: Alkad) -> None:
    if not alkad.owner:
        return
    await alkad.check_session()
    issue = alkad.failure
    loop = asyncio.get_running_loop()
    if not issue or issue.notified or loop.time() < issue.retry_at:
        return
    text = (
        f"⚠️ ALKAD · проект {alkad.project} · сервер {alkad.server}\n"
        f"Панель отклонила авторизацию (код {issue.status}). "
        "Возможно, сессия истекла или изменились права доступа.\n"
        "Карточки игроков продолжат приходить без скриншотов.\n\n"
        "Проверьте доступ к истории, обновите секрет app_alkad_access_token на хосте "
        "и пересоздайте контейнер telegram с compose.alkad.yaml. Не присылайте токены в чат."
    )
    try:
        await send_message(http, token, alkad.owner, text)
    except TelegramError as exc:
        issue.retry_at = loop.time() + max(300 if exc.chat_unavailable else 60, exc.retry_after)
        logger.warning("Telegram: не удалось предупредить владельца об ALKAD | %s", exc)
    else:
        issue.notified = True


async def dispatch(
    sessions: async_sessionmaker[AsyncSession],
    http: httpx2.AsyncClient,
    token: SecretStr,
    refreshes: ScreenshotRefreshes | None = None,
) -> None:
    alkad = refreshes.alkad if refreshes else None
    while True:
        try:
            sent = await send_next_notification(sessions, http, token)
            card = await send_next_card(sessions, http, token, alkad)
            batch = await send_next_batch(sessions, http, token)
            alerted = await send_next_alert(sessions, http, token)
            if refreshes:
                await refreshes.send_next(sessions, http, token)
                await notify_alkad_owner(http, token, refreshes.alkad)
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Telegram: очередь недоступна | %s", type(exc).__name__)
            await asyncio.sleep(5)
            continue
        except TelegramError as exc:
            logger.warning("Telegram: отправка | %s, повтор через %d с", exc, exc.retry_after)
            await asyncio.sleep(exc.retry_after)
            continue
        if sent is not None:
            logger.info("Telegram: уведомление отправлено | решение=%d сообщение=%d", *sent)
        await asyncio.sleep(1 if sent is not None or card or batch or alerted else POLL_SECONDS)


async def expire_limits(sessions: async_sessionmaker[AsyncSession]) -> None:
    while True:
        try:
            async with sessions.begin() as db:
                await db.execute(
                    delete(TelegramActivationLimit).where(
                        TelegramActivationLimit.expires_at < func.now()
                    )
                )
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Telegram: очистка лимитов отложена | %s", type(exc).__name__)
        await asyncio.sleep(3600)


async def run() -> None:
    settings = TelegramSettings()
    token = settings.telegram_bot_token
    if token is None:
        raise SystemExit("Для Telegram нужен секрет app_telegram_bot_token")

    async with (
        open_database_sessions(DatabaseSettings()) as sessions,
        httpx2.AsyncClient(timeout=15) as poll_http,
        httpx2.AsyncClient(timeout=5) as send_http,
        httpx2.AsyncClient(timeout=4, trust_env=False) as alkad_http,
        asyncio.TaskGroup() as tasks,
    ):
        logger.info("Telegram: подписки и отправка уведомлений об автобанах запущены")
        tasks.create_task(expire_limits(sessions))
        tasks.create_task(register_commands(send_http, token))
        alkad = Alkad.configured(alkad_http, settings)
        refreshes = ScreenshotRefreshes(alkad) if alkad else None
        tasks.create_task(listen(sessions, poll_http, token, settings, refreshes))
        tasks.create_task(dispatch(sessions, send_http, token, refreshes))
        tasks.create_task(sync_subscriber_profiles(sessions, send_http, token))


if __name__ == "__main__":
    configure_console_logging()
    asyncio.run(run())
