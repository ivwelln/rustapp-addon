"""Explicit moderator actions. Only the moderation worker holds a RustApp credential."""

import logging
from ipaddress import ip_address

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.rustapp.client import RustAppClient
from app.clients.rustapp.exceptions import (
    RustAppError,
    RustAppHTTPError,
    RustAppRequestNotSent,
    RustAppResponseError,
)
from app.clients.rustapp.moderation import is_player, read, results
from app.crud.moderation import now_ms, set_manual_whitelist
from app.crud.players import whitelisted
from app.crud.telegram_access import grant_filter
from app.models import Decision
from app.models.moderation import TelegramGrant
from app.models.moderation import TelegramKDNotice as Notice
from app.services.moderation.bans import ban_request
from app.services.moderation.collect import fetch_profile
from app.services.moderation.evaluate import KD_COMMENT, MANUAL_KD, MANUAL_REG
from app.services.research.playtime import DAY

logger = logging.getLogger(__name__)


async def active_ban(client: RustAppClient, project: int, sid: str) -> int | None:
    # Don't rely on the potentially stale project-wide ban snapshot.
    for page in range(20):
        data = await read(
            client,
            "/ban/browse",
            project_id=project,
            steam_id=sid,
            sort_by="created",
            limit=50,
            page=page,
        )
        rows = results(data, page=page)
        for ban in rows:
            if (
                not isinstance(ban, dict)
                or ban.get("project_id") != project
                or ban.get("steam_id") != sid
                or type(ban.get("id")) is not int
                or type(ban.get("computed_is_active")) is not bool
            ):
                raise RustAppResponseError("Непроверенная запись истории банов")
            if ban["computed_is_active"]:
                return ban["id"]
        limit, total = data.get("limit", 50), data.get("total")
        if type(limit) is not int or not 1 <= limit <= 50 or len(rows) > limit:
            break
        if total is not None:
            if type(total) is not int or total < page * limit + len(rows):
                break
            if total == page * limit + len(rows):
                return None
            if len(rows) < limit:
                break
        elif len(rows) < limit:
            return None
    raise RustAppResponseError("Неполная история банов")


async def prepare(
    db: AsyncSession, client: RustAppClient, card: Notice, grant: TelegramGrant
) -> Decision | None:
    project, sid = card.project_id, card.steam_id
    if not is_player(sid) or card.created_at <= now_ms() - DAY:
        card.reply = "Карточка устарела, действие не выполнено."
        return None
    if card.action not in ("ban", "allow"):
        card.reply = "Неизвестная команда."
        return None
    # Serialize with claim_ban, not just with other clicks on this message. The ban
    # history is read *after* taking the lock so a concurrent claim cannot slip in.
    await db.execute(select(func.pg_advisory_xact_lock(912_438, project)))
    sending = await db.scalar(
        select(Decision.id).where(
            Decision.project_id == project, Decision.steam_id == sid, Decision.state == "sending"
        )
    )
    if sending:
        card.reply = f"Бан уже на сверке (решение №{sending}). Действие не повторено."
        return None
    current = await active_ban(client, project, sid)
    if current is not None:
        card.reply = f"Игрок уже заблокирован в RustApp (№{current}). Ничего не изменено."
        return None
    if card.action == "allow":
        if await whitelisted(db, project, sid, lock=True):
            card.reply = "Игрок уже в белом списке."
        else:
            await set_manual_whitelist(db, project, sid, True)
            card.reply = "✅ Игрок добавлен в белый список."
        return None

    # An explicit ban is independent of the autoban toggle, team and whitelist.
    # Always validate the owner and address with RustApp, never use an IP from a card.
    profile, _ = await fetch_profile(client, project, sid)
    target_ip = str(ip_address(profile.ip))
    row = await db.scalar(
        select(Decision)
        .where(
            Decision.project_id == project,
            Decision.steam_id == sid,
            Decision.server_id == card.server_id,
            Decision.connected_at == card.connected_at,
        )
        .with_for_update()
    )
    if row and (row.external_id is not None or row.state in ("sending", "confirmed", "superseded")):
        card.reply = f"Для этой сессии уже есть бан по решению №{row.id}. Повтора не будет."
        return None
    if not row:
        row = Decision(
            project_id=project,
            steam_id=sid,
            server_id=card.server_id,
            connected_at=card.connected_at,
            matches={},
        )
        db.add(row)
    row.primary_pattern = MANUAL_REG if card.kind == "registration" else MANUAL_KD
    row.action = "ban"
    row.state = "sending"
    row.reference_ban_id = None
    row.ban_ip = target_ip
    prior_check = row.eligibility
    row.eligibility = None
    row.matches = {
        **row.matches,
        row.primary_pattern: {
            "at": card.created_at,
            "settings": {"action": "ban", "version": 1},
            "evidence": {
                "notice_id": card.id,
                "grant_id": grant.id,
                "discord_id": grant.discord_id,
                "requested_at": now_ms(),
                "prior_check": prior_check,
            },
        },
    }
    await db.flush()
    card.reply = f"Решение №{row.id} принято. Ждём подтверждения RustApp."
    return row


async def process_card_action(
    sessions: async_sessionmaker[AsyncSession], client: RustAppClient, project: int, server: int
) -> bool:
    async with sessions.begin() as db:
        result = await db.execute(
            select(Notice, TelegramGrant)
            .join(TelegramGrant, and_(*grant_filter(Notice.project_id, Notice.chat_id, "cards")))
            .where(
                Notice.project_id == project,
                Notice.server_id == server,
                Notice.action.is_not(None),
            )
            .order_by(Notice.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if not (pair := result.first()):
            return False
        card, grant = pair
        permission = {"ban": "ban", "allow": "whitelist"}.get(card.action)
        if permission not in grant.permissions:
            card.action = None
            card.reply = "Нет прав на это действие."
            return False
        try:
            row = await prepare(db, client, card, grant)
        except (RustAppError, ValueError) as exc:
            logger.warning("Карточка №%d: проверка не удалась | %s", card.id, type(exc).__name__)
            card.reply = "Не удалось проверить баны или профиль RustApp. Повторите позже."
            return False
        finally:
            card.action = None
        if row is None:
            return False
        key, notice, sid = row.id, card.id, row.steam_id
        body = ban_request(key, row.primary_pattern, sid, row.ban_ip, KD_COMMENT)
    # Commit sending before the PUT. On timeout only reconciliation may confirm it;
    # a retry or a second subscriber must never cause a duplicate PUT.
    try:
        await client.put_player_ban(sid, body)
    except RustAppError as exc:
        rejected = isinstance(exc, RustAppRequestNotSent) or (
            isinstance(exc, RustAppHTTPError) and exc.status_code in (400, 401, 403, 404, 422, 429)
        )
        logger.warning("Бан по оповещению №%d: %s", notice, type(exc).__name__)
        async with sessions.begin() as db:
            card = await db.get(Notice, notice, with_for_update=True)
            row = await db.get(Decision, key, with_for_update=True)
            if row.state == "sending":
                if rejected:
                    row.state = "failed"
                if card:
                    card.reply = (
                        "RustApp не принял бан. Попробуйте позже."
                        if rejected
                        else "Результат неясен. Выполняется сверка без повторного бана."
                    )
    return True
