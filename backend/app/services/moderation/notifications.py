import logging
from datetime import UTC, datetime, timedelta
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
from app.services.moderation.patterns.autoregistration import MSK
from app.services.moderation.subscriptions import unsubscribe
from app.services.moderation.telegram_format import reason_text, text

logger = logging.getLogger(__name__)


def format_ban_message(decision: Decision, player_name: str | None) -> str:
    name = text(player_name or "Имя неизвестно", 48)
    pattern = decision.primary_pattern
    if pattern in MANUAL:
        source = "об автореге" if pattern == MANUAL_REG else "K/D"
        title = f"Бан по оповещению {source}"
        evidence = ""
    else:
        title = f"Автобан · {text(pattern)}"
        detail = reason(decision) or "Подробности решения доступны в панели модерации."
        evidence = f"<blockquote>{reason_text(detail)}</blockquote>\n"
    return (
        f"🚫 <b>{title}</b>\n"
        f"<b>{name}</b> · <code>{text(decision.steam_id)}</code>\n\n"
        f"Вердикт: <b>{CHEATING_BAN_REASON}</b> · бессрочно на всех серверах\n"
        f"{evidence}"
        f"✅ Подтверждён RustApp · бан <code>#{decision.external_id}</code>\n"
        f"<i>Решение #{decision.id} · проект {decision.project_id} "
        f"· сервер {decision.server_id}</i>"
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
        f"<b>⚠️ RustApp · {text(alert.problem, 180)}</b>",
        f"<code>{text(alert.endpoint, 200)}</code>",
        f"Случаев: {alert.occurrences} · проект №{alert.project_id}",
        f"Последний сбой: {alert.last_at.astimezone(MSK):%d.%m %H:%M:%S} МСК",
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
                TelegramRustAppAlert.occurrences > 0,
                TelegramRustAppAlert.due_at <= func.now(),
                authorized(TelegramRustAppAlert.project_id, TelegramSubscription.chat_id, "errors"),
            )
            .order_by(TelegramRustAppAlert.due_at, TelegramRustAppAlert.last_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if alert is None:
            return False
        try:
            await send_message(http, token, alert.chat_id, format_rustapp_alert(alert), html=True)
        except TelegramError as exc:
            if not exc.chat_unavailable:
                raise
            await unsubscribe(db, alert.chat_id)
            return False
        alert.occurrences = 0
        alert.due_at = datetime.now(UTC) + timedelta(minutes=1)
        return True
