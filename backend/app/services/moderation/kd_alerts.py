"""Private K/D and registration cards, built from collected data, never from callback input."""

import asyncio
import logging
from collections import deque
from datetime import datetime

import httpx2
from pydantic import SecretStr
from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.alkad import Alkad, Screenshot
from app.clients.rustapp.moderation import is_player
from app.clients.telegram import TelegramError, send_message, send_screenshots
from app.crud.moderation import now_ms
from app.crud.telegram_access import authorized, grant_filter
from app.models import (
    CombatDeath,
    CombatKill,
    PlayerData,
    PlayerPlaytime,
    ReferenceBan,
    TelegramSubscription,
)
from app.models.moderation import TelegramGrant
from app.models.moderation import TelegramKDNotice as Notice
from app.services.moderation.evaluate import REGISTRATION
from app.services.moderation.facts import Session
from app.services.moderation.patterns.autoregistration import MSK
from app.services.moderation.subscriptions import unsubscribe
from app.services.moderation.telegram_format import number, registration_period, text
from app.services.moderation.weapons import RANGED_WEAPONS
from app.services.research.playtime import DAY

logger = logging.getLogger(__name__)


def high_kd(kills: int, deaths: int) -> bool:
    return kills > 5 * max(1, deaths)


# Pre-upgrade queued cards are plain text, including arbitrary player nicknames.
HTML_CARD = "tg-html-v1:"


def duration(seconds: object) -> str:
    if type(seconds) is not int or seconds < 0:
        return "—"
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    if hours:
        return f"{hours} ч" + (f" {minutes} мин" if minutes else "")
    return f"{minutes} мин" if minutes else f"{seconds} с"


def clock(at: int) -> str:
    return datetime.fromtimestamp(at / 1000, MSK).strftime("%d.%m %H:%M")


def steam_ban(value: object) -> str:
    if isinstance(value, dict):
        value = value.get("count", value.get("exists"))
    if isinstance(value, bool):
        return "да" if value else "нет"
    return str(value) if type(value) is int else "—"


def event_line(at: int, event: dict, opponent: object) -> str:
    fields = [clock(at), text(event.get("weapon"), 28)]
    distance = event.get("distance")
    if type(distance) in (float, int) and distance >= 0:
        fields.append(f"{number(distance)} м")
    if event.get("head") is True:
        fields.append("в голову")
    line = " · ".join(fields)
    if is_player(opponent):
        line += f"\n<code>{opponent}</code>"
    return line


def details_block(title: str, rows: list[str]) -> str:
    body = "\n".join(rows)
    tag = "blockquote expandable" if body.count("\n") >= 3 else "blockquote"
    return f"<b>{title}</b>\n<{tag}>{body}</blockquote>"


def format_card(
    session: Session,
    at: int,
    responses: dict,
    kills: list[dict],
    deaths: list[tuple[int, int]],
    bans: list[tuple[int, dict]],
    project_ms: int | None,
    registration: dict | None = None,
) -> str:
    def payload(key):
        return responses.get(key, {}).get("payload", {})

    details = payload("details")
    player = details.get("player") or {}
    network = player.get("ip_details") or {}
    steam = player.get("steam_data") or {}
    entity = details.get("entity")
    seconds = entity.get("seconds_connected") if isinstance(entity, dict) else None
    sid = session.steam_id
    k, d = len(kills), len(deaths)
    ratio = number(k / max(1, d))
    title = (
        registration_header(registration) if registration else f"<b>🎯 Высокий K/D · {ratio}</b>"
    )
    score = f"Убийства: <b>{k}</b>   Смерти: <b>{d}</b>"
    if registration:
        score = f"K/D: <b>{ratio}</b>   " + score
    lines = [
        title,
        "",
        f"<b>{text(player.get('steam_name'), 48)}</b> · <code>{text(sid, 17)}</code>",
        f"Сервер №{session.server_id} · {clock(at)} МСК",
        "",
        score,
        "<i>За 24 ч · только дальнобойные убийства</i>",
    ]
    hours = steam.get("rust_hours_total")
    rust = f"{number(hours)} ч" if type(hours) in (float, int) and hours >= 0 else "—"
    played = duration(project_ms // 1000 if project_ms is not None else None)
    lines.extend(
        [
            "",
            "<b>⏱ Время в игре</b>",
            f"Сессия: {duration(seconds)} · Rust: {rust}",
            f"На проекте за год: {played}",
        ]
    )
    location = [
        text(network[key], 48) for key in ("city", "country_code", "provider") if network.get(key)
    ]
    if location:
        lines.append("📍 " + " · ".join(location))
    reports = payload("reports")
    reasons = list(
        dict.fromkeys(
            text(r["reason"], 35)
            for r in reports.get("results") or []
            if isinstance(r, dict) and r.get("reason")
        )
    )
    count = reports.get(
        "total", len(reports["results"]) if isinstance(reports.get("results"), list) else None
    )
    lines.extend(
        [
            "",
            "<b>🔎 Проверки и жалобы</b>",
            f"Проверки: {text(payload('checks').get('total'), 9)} · Репорты: {text(count, 9)}",
        ]
    )
    if reasons:
        lines.append(" · ".join(reasons[:3]))
    if bans:
        lines.append(
            "Баны в базе: "
            + "; ".join(f"№{key} {text(ban.get('reason'), 40)}" for key, ban in bans[:3])
        )
    flags = steam.get("ban_data")
    if isinstance(flags, dict):
        labels = [("vac_ban", "VAC"), ("game_ban", "игровые"), ("community_ban", "сообщество")]
        active = [
            f"{label}: {value}"
            for key, label in labels
            if (value := steam_ban(flags.get(key))) not in ("нет", "0", "—")
        ]
        if active:
            lines.append("Steam · " + " · ".join(active))
    team = player.get("team")
    if isinstance(team, list):
        members = details.get("team") or []
        names = {
            m["steam_id"]: text(m["steam_name"], 25)
            for m in members
            if isinstance(m, dict) and is_player(m.get("steam_id")) and m.get("steam_name")
        }
        ids = list(dict.fromkeys(x for x in team if is_player(x) and x != sid))
        if ids:
            rows = [f"{names.get(x, '')} <code>{x}</code>".strip() for x in ids[:8]]
            lines.extend(["", details_block(f"👥 Команда · {len(ids)}", rows)])
        else:
            lines.append("Без команды")
    if kills:
        rows = [event_line(kill["created_at"], kill, kill.get("victim")) for kill in kills[:5]]
        lines.extend(["", details_block("🎯 Последние убийства", rows)])
    if deaths:
        feed = {
            e.get("id"): e for e in payload("kill-feed").get("results") or [] if isinstance(e, dict)
        }
        rows = []
        for key, when in deaths[:5]:
            event = feed.get(key, {})
            actor = event.get("initiator")
            attacker = actor.get("steam_id") if isinstance(actor, dict) else None
            rows.append(event_line(when, event, attacker))
        lines.extend(["", details_block("☠️ Последние смерти", rows)])
    return "\n".join(lines)


def registration_header(matches: dict) -> str:
    codes = [c for c in ("P18", "P19", "P02", "P01") if c in matches]
    signed = matches[codes[0]]["evidence"]["signed_at"]
    registered = datetime.fromtimestamp(signed / 1000, MSK)
    priority = any(matches[c]["settings"]["action"] == "review" for c in codes)
    label = "приоритет" if priority else "наблюдение"
    lines = [f"<b>🔎 Возможный авторег · {label}</b>", f"Steam: {registered:%d.%m.%Y %H:%M:%S} МСК"]
    for code in codes:
        info = matches[code]["evidence"]
        if code in ("P01", "P02"):
            closest = min(info["bans"], key=lambda b: abs(b["signed_at"] - signed))
            gap = abs(closest["signed_at"] - signed) / 1000
            trial = f" (тест ±{info['trial_seconds']} с)" if info.get("trial_seconds") else ""
            note = f"бан №{closest['id']} · разница {number(gap)} с{trial}"
        elif code == "P18":
            note = "регистрация 06–10.02.2019"
        else:
            window = registration_period(info["start_s"], info["end_s"])
            note = f"серия №{info['batch_id']} · {window}"
        lines.append(f"<code>{code}</code> · {note}")
    lines.append("<i>Дата не доказывает нарушение. По ней автобана нет.</i>")
    return "\n".join(lines)


async def queue_registration_cards(
    db: AsyncSession, session: Session, at: int, matches: dict
) -> None:
    if REGISTRATION.intersection(matches):
        await queue_player_cards(db, session, at, matches)


async def queue_kd_cards(db: AsyncSession, session: Session, at: int) -> None:
    await queue_player_cards(db, session, at, None)


async def queue_player_cards(
    db: AsyncSession, session: Session, at: int, registration: dict | None
) -> None:
    kind = "registration" if registration else "kd"
    project, sid = session.project_id, session.steam_id
    # Lock only the subscription rows we actually need to deliver to.
    existing = (
        select(Notice.id)
        .where(
            Notice.project_id == project,
            Notice.steam_id == sid,
            Notice.server_id == session.server_id,
            Notice.connected_at == session.connected_at,
            Notice.chat_id == TelegramSubscription.chat_id,
            Notice.kind == kind,
        )
        .exists()
    )
    subscribers = select(TelegramSubscription.chat_id).where(
        authorized(project, TelegramSubscription.chat_id, "cards"), ~existing
    )
    if await db.scalar(subscribers.limit(1)) is None:
        return
    kills = list(
        await db.scalars(
            select(CombatKill.facts)
            .where(
                CombatKill.project_id == project,
                CombatKill.steam_id == sid,
                CombatKill.at.between(at - DAY, at),
                func.lower(func.btrim(CombatKill.facts["weapon"].astext)).in_(RANGED_WEAPONS),
            )
            .order_by(CombatKill.at.desc(), CombatKill.event_id.desc())
        )
    )
    if not registration and len(kills) <= 5:
        return
    deaths = (
        await db.execute(
            select(CombatDeath.event_id, CombatDeath.at)
            .where(
                CombatDeath.project_id == project,
                CombatDeath.steam_id == sid,
                CombatDeath.at.between(at - DAY, at),
            )
            .order_by(CombatDeath.at.desc())
        )
    ).all()
    if not registration and not high_kd(len(kills), len(deaths)):
        return
    bans = (
        await db.execute(
            select(ReferenceBan.ban_id, ReferenceBan.payload)
            .where(
                ReferenceBan.project_id == project,
                ReferenceBan.steam_id == sid,
            )
            .order_by(ReferenceBan.at.desc())
            .limit(3)
        )
    ).all()
    responses = await db.scalar(
        select(PlayerData.responses).where(
            PlayerData.project_id == project, PlayerData.steam_id == sid
        )
    )
    times = await db.get(PlayerPlaytime, (project, sid), populate_existing=True)
    project_ms = times.annual_ms if times else None
    if times and times.live_session_key == session.connected_at and times.live_ms is not None:
        if times.annual_before == times.live_started_at and project_ms is not None:
            project_ms += times.live_ms
    card = HTML_CARD + format_card(
        session, at, responses or {}, kills, deaths, bans, project_ms, registration
    )
    chats = list(await db.scalars(subscribers.with_for_update()))
    if chats:
        await db.execute(
            insert(Notice)
            .values(
                [
                    dict(
                        project_id=project,
                        steam_id=sid,
                        server_id=session.server_id,
                        connected_at=session.connected_at,
                        created_at=at,
                        chat_id=chat,
                        card=card,
                        kind=kind,
                    )
                    for chat in chats
                ]
            )
            .on_conflict_do_nothing()
        )


async def send_next_card(
    sessions: async_sessionmaker[AsyncSession],
    http: httpx2.AsyncClient,
    token: SecretStr,
    alkad: Alkad | None = None,
) -> bool:
    images: tuple[Screenshot, ...] = ()
    async with sessions.begin() as db:
        result = await db.execute(
            select(Notice, TelegramGrant.permissions)
            .join(TelegramGrant, and_(*grant_filter(Notice.project_id, Notice.chat_id, "cards")))
            .where(
                ((Notice.message_id.is_(None)) & (Notice.created_at > now_ms() - DAY))
                | Notice.reply.is_not(None)
            )
            .order_by(Notice.reply.is_not(None).desc(), Notice.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if not (pair := result.first()):
            return False
        notice, rights = pair
        card_id = notice.id
        try:
            if notice.reply:
                await send_message(
                    http, token, notice.chat_id,
                    f"{text(notice.reply, 220)}\n<code>{text(notice.steam_id)}</code>",
                    html=True,
                )
                notice.reply = None
            else:
                url = f"https://rustapp.io/{notice.project_id}/players?player={notice.steam_id}"
                keyboard = [[{"text": "Открыть в RustApp", "url": url}]]
                for permission, action, label in (
                    ("ban", "ban", "🚫 Заблокировать за чит"),
                    ("whitelist", "allow", "✅ В белый список"),
                ):
                    if permission in rights:
                        keyboard.append([{
                            "text": label, "callback_data": f"kd:{action}:{notice.id}"
                        }])
                if (
                    alkad is not None
                    and "screenshots" in rights
                    and notice.project_id == alkad.project
                    and notice.server_id == alkad.server
                ):
                    keyboard.append([{
                        "text": "📸 Обновить скриншоты", "callback_data": f"kd:shots:{notice.id}"
                    }])
                    images = await alkad.screenshots(notice.steam_id)
                notice.message_id = await send_message(
                    http, token, notice.chat_id, notice.card.removeprefix(HTML_CARD),
                    keyboard=keyboard, html=notice.card.startswith(HTML_CARD),
                )
        except TelegramError as exc:
            if not exc.chat_unavailable:
                raise
            await unsubscribe(db, notice.chat_id)
            return True
    # Commit the card receipt first. A failed album must never replay a ban keyboard.
    if images:
        await deliver_screenshots(sessions, http, token, card_id, images)
    return True


def screenshot_card(card_id: int):
    return (
        select(Notice)
        .join(TelegramGrant, and_(*grant_filter(Notice.project_id, Notice.chat_id, "cards")))
        .where(
            Notice.id == card_id,
            Notice.message_id.is_not(None),
            Notice.created_at > now_ms() - DAY,
            TelegramGrant.permissions.contains(["screenshots"]),
        )
    )


async def deliver_screenshots(
    sessions: async_sessionmaker[AsyncSession],
    http: httpx2.AsyncClient,
    token: SecretStr,
    card_id: int,
    images: tuple[Screenshot, ...],
    *,
    manual: bool = False,
) -> None:
    # Re-check the subscription and rights after downloading, including /stop and revocation.
    async with sessions.begin() as db:
        card = await db.scalar(
            screenshot_card(card_id).with_for_update(read=True, of=TelegramGrant)
        )
        if not card or not card.message_id:
            return
        if images:
            try:
                async with asyncio.timeout(10):
                    await send_screenshots(
                        http, token, card.chat_id, card.message_id, card.steam_id, images
                    )
                return
            except (TelegramError, TimeoutError) as exc:
                logger.warning("Telegram: не удалось отправить снимки ALKAD | %s", exc)
        if manual:
            text = (
                "Не удалось отправить снимки. Попробуйте позже."
                if images
                else "Нет доступных снимков за 24 часа или ALKAD временно недоступен."
            )
            await send_message(http, token, card.chat_id, text, reply_to=card.message_id)


class ScreenshotRefreshes:
    """Single dispatcher for automatic and manual downloads; never block Telegram polling."""

    def __init__(self, alkad: Alkad):
        self.alkad = alkad
        self.pending: deque[int] = deque()
        self.recent: set[int] = set()

    async def request(self, db: AsyncSession, actor: int, message: int, key: int) -> str:
        card = await db.scalar(
            screenshot_card(key).where(
                Notice.project_id == self.alkad.project,
                Notice.server_id == self.alkad.server,
                Notice.chat_id == actor,
                Notice.message_id == message,
            )
        )
        if not card:
            return "Эта карточка недоступна или устарела."
        if actor in self.recent or key in self.pending:
            return "Обновлять скриншоты можно раз в 30 секунд."
        if len(self.pending) >= 5:
            return "Очередь обновлений заполнена. Попробуйте позже."
        self.recent.add(actor)
        asyncio.get_running_loop().call_later(30, self.recent.discard, actor)
        self.pending.append(key)
        return "📸 Запрашиваю последние снимки ALKAD…"

    async def send_next(
        self, sessions: async_sessionmaker[AsyncSession], http: httpx2.AsyncClient, token: SecretStr
    ) -> None:
        if not self.pending:
            return
        key = self.pending.popleft()
        async with sessions() as db:
            card = await db.scalar(screenshot_card(key))
            if not card:
                return
            sid = card.steam_id
        images = await self.alkad.screenshots(sid, refresh=True)
        await deliver_screenshots(sessions, http, token, key, images, manual=True)


async def request_action(
    db: AsyncSession, project: int, actor: int, message: int, key: int, action: str
) -> str:
    # Never accept a SteamID from Telegram. /stop cascades to the owner's cards.
    card = await db.scalar(
        select(Notice)
        .where(
            Notice.id == key,
            Notice.project_id == project,
            Notice.chat_id == actor,
            Notice.message_id == message,
            Notice.created_at > now_ms() - DAY,
        )
        .with_for_update()
    )
    if card is None:
        return "Эта карточка недоступна или устарела."
    if card.action or card.reply:
        return "Действие уже принято, дождитесь результата."
    card.action = action
    return "Проверяем действующие баны в RustApp. Результат придёт сообщением."
