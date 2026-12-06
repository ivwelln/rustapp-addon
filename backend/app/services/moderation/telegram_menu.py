"""Private moderation console for the Telegram bot."""

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.telegram import InlineKeyboard
from app.core.config import TelegramSettings
from app.crud.moderation_control import (
    autoban_enabled,
    player_poll_seconds,
    set_autoban,
    set_player_poll_seconds,
)
from app.models import Decision, RustAppRequest
from app.services.dashboard.decisions import decision_details
from app.services.moderation.subscriptions import handle_subscription

logger = logging.getLogger(__name__)
POLL_OPTIONS = (30, 60, 90, 120, 150)
RECENT_LIMIT = 8
RESTRICTED = "Управление доступно только разрешённым модераторам в личном чате с ботом."
STATES = {
    "pending": "Ожидает отправки", "sending": "На сверке", "confirmed": "Бан подтверждён",
    "superseded": "Уже заблокирован", "failed": "Ошибка", "cancelled": "Не отправлено",
    "recorded": "Зафиксировано",
}
VERDICTS = {
    "confirmed_cheating": "Чит подтверждён", "false_positive": "Ложное срабатывание",
    "inconclusive": "Недостаточно доказательств",
}
OUTCOMES = {
    "eligible": "Допуск к бану подтверждён",
    "protected": "Достигнут порог белого списка по часам",
    "whitelisted": "Игрок в белом списке",
    "review_rejected": "Вердикт не подтверждает нарушение",
    "session_changed": "Игрок уже не в исходной сессии",
    "session_unavailable": "Не подтверждена длительность текущей сессии",
    "client_unconfirmed": "Не подтверждён пиратский клиент",
    "server_changed": "Игрок не на сервере наблюдения",
    "report_session_expired": "Превышен предел длительности сессии для P11",
    "profile_changed": "Профиль больше не соответствует условиям отправки",
    "reference_ban_unavailable": "Не подтверждён исходный бан",
    "no_ban_rule": "Нет актуального правила для отправки",
    "has_teammate": "Подтверждено наличие тиммейта",
    "team_unavailable": "Не подтверждён состав команды",
    "non_positive_kd": "Убийств не больше, чем смертей",
    "combat_unavailable": "Не подтверждены убийства и смерти за боевое окно",
    "stats_unavailable": "Годовая статистика недоступна",
    "incomplete_stats": "Годовая статистика неполная",
}


@dataclass(frozen=True)
class View:
    text: str
    keyboard: InlineKeyboard | None = None


@dataclass(frozen=True)
class Reply:
    chat_id: int | None = None
    view: View | None = None
    query_id: str | None = None
    message_id: int | None = None
    alert: str | None = None


def button(text: str, action: str) -> dict[str, str]:
    return {"text": text, "callback_data": action}


def private_sender(message: dict, sender: object) -> int | None:
    chat = message.get("chat")
    if not isinstance(chat, dict) or chat.get("type") != "private":
        return None
    if not isinstance(sender, dict) or sender.get("is_bot") is not False:
        return None
    user_id = sender.get("id")
    if type(user_id) is int and user_id > 0 and user_id == chat.get("id"):
        return user_id
    return None


async def home(db: AsyncSession, project: int) -> View:
    enabled = await autoban_enabled(db, project)
    seconds = await player_poll_seconds(db, project)
    return View(
        f"Управление RustApp · проект №{project}\n\n"
        f"Автобаны: {'включены' if enabled else 'выключены'}\n"
        f"Интервал проверок: {seconds} с",
        [
            [button("Выключить автобаны", "autoban:off") if enabled
             else button("Включить автобаны", "autoban:on")],
            [button("Интервал проверок", "interval"), button("Запросы RustApp", "stats")],
            [button("Последние решения", "decisions"), button("Выданные баны", "bans")],
        ],
    )


async def intervals(db: AsyncSession, project: int, *, saved: bool = False) -> View:
    seconds = await player_poll_seconds(db, project)
    choices = [
        button(f"{'✓ ' if value == seconds else ''}{value} с", f"interval:{value}")
        for value in POLL_OPTIONS
    ]
    message = "Интервал сохранён." if saved else "Выберите новый интервал плановых проверок."
    return View(
        f"{message}\nТекущий интервал: {seconds} с.",
        [choices[:3], choices[3:], [button("‹ Меню", "menu")]],
    )


async def request_stats(db: AsyncSession) -> View:
    now = datetime.now(UTC)
    at = RustAppRequest.requested_at
    minute, quarter, hour, day = (
        await db.execute(
            select(
                func.count().filter(at >= now - timedelta(minutes=1)),
                func.count().filter(at >= now - timedelta(minutes=15)),
                func.count().filter(at >= now - timedelta(hours=1)),
                func.count(),
            ).where(at.between(now - timedelta(days=1), now))
        )
    ).one()
    return View(
        f"Запросы к RustApp · счётчики этой установки\n\n"
        f"За 1 минуту: {minute}\nЗа 15 минут: {quarter}\nЗа час: {hour}\nЗа сутки: {day}\n\n"
        f"Обновлено: {now:%H:%M:%S} UTC",
        [[button("Обновить", "stats"), button("‹ Меню", "menu")]],
    )


async def recent_decisions(db: AsyncSession, project: int, kind: str) -> View:
    query = select(Decision).where(Decision.project_id == project)
    if kind == "bans":
        query = query.where(Decision.state == "confirmed", Decision.external_id.is_not(None))
    rows = (await db.scalars(query.order_by(Decision.id.desc()).limit(RECENT_LIMIT))).all()
    heading = "Последние выданные автобаны" if kind == "bans" else "Последние решения модерации"
    keyboard = [
        [button(
            f"№{row.id} · {row.primary_pattern} · {STATES.get(row.state, row.state)}",
            f"decision:{kind}:{row.id}",
        )]
        for row in rows
    ]
    keyboard.append([button("Обновить", kind), button("‹ Меню", "menu")])
    text = "Выберите запись для просмотра." if rows else "Подходящих записей пока нет."
    return View(f"{heading} · проект №{project}\n\n{text}", keyboard)


def format_time(value: object) -> str:
    if type(value) is not int:
        return "—"
    try:
        return datetime.fromtimestamp(value / 1000, tz=UTC).strftime("%d.%m.%Y %H:%M:%S UTC")
    except (ValueError, OSError, OverflowError):
        return "—"


def show_decision(row: Decision, kind: str) -> View:
    data = decision_details(row)
    pattern = data["pattern"]
    lines = [
        f"Решение №{row.id} · {pattern}",
        STATES.get(row.state, row.state),
        f"SteamID: {row.steam_id}",
        f"Проект №{row.project_id} · сервер №{row.server_id}",
        f"Срабатывание: {format_time(data['at'])}",
    ]
    if data["ban_id"]:
        lines.append(f"Бан RustApp: №{data['ban_id']}")
    if data["reference_ban_id"]:
        lines.append(f"Исходный бан: №{data['reference_ban_id']}")
    lines.extend(("", f"Основание: {data['reason'][:500] or '—'}"))
    if data["verdict"]:
        lines.append(f"Вердикт модератора: {VERDICTS.get(data['verdict'], '—')}")
    if data["verdict_note"]:
        lines.append(f"Комментарий: {data['verdict_note'][:350]}")
    if check := data["eligibility"]:
        outcome = check.get("outcome", "")
        lines.append(f"Проверка перед отправкой: {OUTCOMES.get(outcome, outcome)[:160]}")
        if check.get("diagnostic"):
            lines.append(f"Подробности: {str(check['diagnostic'])[:200]}")
        if check.get("combat_kills") is not None:
            lines.append(f"K/D в окне: {check['combat_kills']} / {check['combat_deaths']}")
        if type(check.get("project_ms")) is int:
            lines.append(f"Часы за год по проекту: {check['project_ms'] / 3_600_000:.2f}")
    rules = data["rules"]
    if rules:
        lines.append("Сработавшие правила: " + ", ".join(rule["code"] for rule in rules))
    evidence = next((rule["evidence"] for rule in rules if rule["code"] == pattern), {})
    for label, items in (("Убийства", evidence.get("kills", [])),
                         ("Репорты", evidence.get("reports", []))):
        if items:
            ids = ", ".join(f"№{item['id']}" for item in items[:5])
            lines.append(f"{label}: {len(items)} ({ids}{', …' if len(items) > 5 else ''})")
    if row.external_id is not None:
        query = urlencode({"ban-view-id": row.external_id, "ban-view-project": row.project_id})
        url = f"https://rustapp.io/{row.project_id}/bans?{query}"
    else:
        url = f"https://rustapp.io/{row.project_id}/players?{urlencode({'player': row.steam_id})}"
    return View("\n".join(lines), [
        [{"text": "Открыть в RustApp", "url": url}],
        [button("‹ К списку", kind), button("Меню", "menu")],
    ])


async def action_view(db: AsyncSession, project: int, action: str) -> View | None:
    if action == "menu":
        return await home(db, project)
    if action in {"autoban:on", "autoban:off"}:
        # Express the desired state so old or repeated button presses cannot flip it back.
        enabled = action == "autoban:on"
        if await autoban_enabled(db, project, lock=True) != enabled:
            await set_autoban(db, project, enabled)
            logger.info("Telegram: автобаны=%s | проект=%d", enabled, project)
        return await home(db, project)
    if action == "interval":
        return await intervals(db, project)
    options = {f"interval:{seconds}": seconds for seconds in POLL_OPTIONS}
    if action in options:
        seconds = options[action]
        await set_player_poll_seconds(db, project, seconds)
        logger.info("Telegram: интервал проверок=%d с | проект=%d", seconds, project)
        return await intervals(db, project, saved=True)
    if action == "stats":
        return await request_stats(db)
    if action in {"decisions", "bans"}:
        return await recent_decisions(db, project, action)
    match = re.fullmatch(r"decision:(decisions|bans):([1-9][0-9]{0,18})", action)
    if match and (key := int(match[2])) <= 2**63 - 1:
        query = select(Decision).where(Decision.project_id == project, Decision.id == key)
        if match[1] == "bans":
            query = query.where(Decision.state == "confirmed", Decision.external_id.is_not(None))
        row = await db.scalar(query)
        return show_decision(row, match[1]) if row else View(
            "Решение не найдено.", [[button("‹ К списку", match[1])]],
        )
    return None


async def route_update(
    db: AsyncSession, update: dict, username: str, settings: TelegramSettings
) -> Reply | None:
    project, admins = settings.rustapp_project_id, settings.telegram_admin_user_ids
    callback = update.get("callback_query")
    if isinstance(callback, dict):
        query_id, message = callback.get("id"), callback.get("message")
        if not isinstance(query_id, str) or not query_id:
            return None
        if not isinstance(message, dict):
            return Reply(query_id=query_id, alert=RESTRICTED)
        actor = private_sender(message, callback.get("from"))
        if actor not in admins:
            return Reply(query_id=query_id, alert=RESTRICTED)
        message_id, action = message.get("message_id"), callback.get("data")
        if type(message_id) is not int or message_id <= 0 or not isinstance(action, str):
            return Reply(query_id=query_id, alert="Эта кнопка устарела. Откройте /menu.")
        view = await action_view(db, project, action)
        if view is None:
            return Reply(query_id=query_id, alert="Эта кнопка устарела. Откройте /menu.")
        return Reply(actor, view, query_id, message_id)

    message = update.get("message")
    if not isinstance(message, dict) or not isinstance(text := message.get("text"), str):
        return None
    words = text.split(maxsplit=1)
    if not words:
        return None
    command, _, recipient = words[0].partition("@")
    if recipient and recipient.casefold() != username:
        return None
    actor = private_sender(message, message.get("from"))
    if command in {"/menu", "/id"}:
        if actor is None:
            return None
        if command == "/id":
            return Reply(actor, View(f"Ваш Telegram ID: {actor}"))
        return Reply(actor, await home(db, project) if actor in admins else View(RESTRICTED))
    result = await handle_subscription(db, update, username)
    if result is None:
        return None
    chat_id, subscription = result
    if command == "/start" and actor in admins:
        menu = await home(db, project)
        return Reply(chat_id, View(f"{subscription}\n\n{menu.text}", menu.keyboard))
    return Reply(chat_id, View(subscription))
