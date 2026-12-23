import logging
from datetime import UTC, datetime, timedelta
from html import escape
from urllib.parse import urlencode

import httpx2
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.telegram import TelegramError, send_message
from app.crud.telegram_access import authorized
from app.models import Decision, PlayerData, TelegramBanNotification, TelegramSubscription
from app.models.moderation import TelegramRustAppAlert
from app.services.dashboard.decisions import reason
from app.services.moderation.bans import CHEATING_BAN_REASON
from app.services.moderation.evaluate import MANUAL, MANUAL_REG
from app.services.moderation.subscriptions import unsubscribe

logger = logging.getLogger(__name__)


def format_ban_message(decision: Decision, player_name: str | None) -> str:
    name = " ".join((player_name or "").split())[:100] or "Имя неизвестно"
    pattern = decision.primary_pattern
    manual = pattern in MANUAL
    client = "" if manual else " · пиратский клиент"
    title = "Блокировка по оповещению K/D" if manual else "Автоматическая блокировка"
    if pattern == MANUAL_REG:
        title = "Ручная блокировка по оповещению о регистрации Steam"
    # A previous bot image may not yet understand a new detector's evidence.
    evidence = reason(decision)
    if not evidence:
        logger.warning("Telegram: нет описания правила %s | решение=%s", pattern, decision.id)
        evidence = "Подробности решения доступны в панели модерации."
    return (
        f"🚫 <b>{title}</b>\n\n"
        "👤 <b>Игрок</b>\n"
        f"{escape(name, quote=False)}{client}\n"
        f"SteamID <code>{escape(decision.steam_id, quote=False)}</code>\n"
        f"Проект {decision.project_id} · сервер наблюдения {decision.server_id}\n\n"
        "⚠️ <b>Причина бана</b>\n"
        f"{CHEATING_BAN_REASON} · правило <code>{escape(pattern, quote=False)}</code>\n"
        f"<blockquote>{escape(evidence[:500], quote=False)}</blockquote>\n\n"
        "⚖️ <b>Вердикт модерации</b>\n"
        "Бессрочный бан на всех серверах проекта\n"
        "✅ Подтверждён RustApp\n\n"
        f"Бан <code>#{decision.external_id}</code> · решение <code>#{decision.id}</code>"
    )


async def send_next_notification(
    sessions: async_sessionmaker[AsyncSession],
    http: httpx2.AsyncClient,
    token: SecretStr,
) -> tuple[int, int] | None:
    details = PlayerData.responses["details"]["payload"]["player"]["steam_name"].astext
    overview = PlayerData.responses["browse-full"]["payload"]["steam_name"].astext
    name = func.coalesce(func.nullif(details, ""), overview)
    async with sessions.begin() as db:
        result = await db.execute(
            select(TelegramBanNotification, Decision, name)
            .join(Decision, Decision.id == TelegramBanNotification.decision_id)
            .join(
                TelegramSubscription,
                (TelegramSubscription.chat_id == TelegramBanNotification.chat_id)
                & (TelegramSubscription.subscribed_at == TelegramBanNotification.subscription_at),
            )
            .outerjoin(
                PlayerData,
                (PlayerData.project_id == Decision.project_id)
                & (PlayerData.steam_id == Decision.steam_id),
            )
            .where(
                TelegramBanNotification.message_id.is_(None),
                authorized(Decision.project_id, TelegramSubscription.chat_id, "notifications"),
            )
            .order_by(TelegramBanNotification.decision_id, TelegramBanNotification.chat_id)
            .limit(1)
            .with_for_update(of=TelegramSubscription, skip_locked=True)
        )
        row = result.one_or_none()
        if row is None:
            return None
        notice, decision, player_name = row
        query = urlencode({"player": decision.steam_id})
        try:
            notice.message_id = await send_message(
                http,
                token,
                notice.chat_id,
                format_ban_message(decision, player_name),
                player_url=f"https://rustapp.io/{decision.project_id}/players?{query}",
            )
        except TelegramError as exc:
            if not exc.chat_unavailable:
                raise
            await unsubscribe(db, notice.chat_id)
            logger.info("Telegram: подписка недоступного чата удалена | решение=%d", decision.id)
            return None
        return notice.decision_id, notice.message_id


def format_rustapp_alert(alert: TelegramRustAppAlert) -> str:
    lines = [
        f"⚠️ RustApp · {alert.problem}",
        f"Проект №{alert.project_id}",
        alert.endpoint,
        f"Последний сбой: {alert.last_at.astimezone(UTC):%d.%m.%Y %H:%M:%S} UTC",
        f"Случаев: {alert.occurrences}",
    ]
    if alert.retry_seconds is not None:
        lines.append(f"Retry-After: {alert.retry_seconds} с")
    elif alert.problem.startswith("HTTP 429"):
        lines.append("Без Retry-After: общая пауза 60 с")
    return "\n".join(lines)


async def send_next_alert(
    sessions: async_sessionmaker[AsyncSession], http: httpx2.AsyncClient, token: SecretStr
) -> bool:
    async with sessions.begin() as db:
        alert = await db.scalar(
            select(TelegramRustAppAlert)
            .join(TelegramSubscription)
            .where(
                TelegramRustAppAlert.occurrences > 0, TelegramRustAppAlert.due_at <= func.now(),
                authorized(TelegramRustAppAlert.project_id, TelegramSubscription.chat_id, "errors"),
            )
            .order_by(TelegramRustAppAlert.due_at, TelegramRustAppAlert.last_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if alert is None:
            return False
        try:
            await send_message(http, token, alert.chat_id, format_rustapp_alert(alert))
        except TelegramError as exc:
            if not exc.chat_unavailable:
                raise
            await unsubscribe(db, alert.chat_id)
            return False
        alert.occurrences = 0
        alert.due_at = datetime.now(UTC) + timedelta(minutes=1)
        return True
