import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from ipaddress import ip_address
from time import time_ns

from pydantic import ValidationError
from sqlalchemy import BigInteger, func, literal, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.clients.rustapp.client import RustAppClient
from app.clients.rustapp.exceptions import (
    PlayerNotOnline,
    RustAppHTTPError,
    RustAppRequestNotSent,
    RustAppResponseError,
    RustAppTransportError,
)
from app.clients.rustapp.moderation import Profile, is_player, read, results
from app.core.config import ModerationSettings
from app.crud.moderation import archive, claim_ban, now_ms
from app.crud.moderation_control import autoban_enabled, project_patterns
from app.crud.player_data import known_sessions
from app.crud.players import whitelist_for_playtime, whitelisted
from app.crud.presence import player_is_afk, presence_is_current, save_presence
from app.models import (
    Decision,
    PlayerData,
    PlayerPlaytime,
    PlayerPresence,
    ReferenceBan,
    TelegramBanNotification,
    TelegramSubscription,
)
from app.models.moderation import TelegramKDNotice
from app.services.moderation.collect import (
    cache_profile,
    fetch_profile,
)
from app.services.moderation.eligibility import (
    ban_kd_blocker,
    cached_project_ms,
    hours_proof_is_current,
    verify_ban_hours,
    verify_solo_player,
)
from app.services.moderation.evaluate import (
    KILL_PATTERNS,
    MANUAL_KD,
    PRIORITY,
    current_match,
    describe,
    has_ranged_evidence,
)
from app.services.moderation.facts import MINUTE
from app.services.moderation.patterns.private_profile_location import matches_network
from app.services.moderation.playtime import WHITELIST_PLAYTIME_MS, check_live_playtime

logger = logging.getLogger(__name__)

PROFILE_TTL_MS = 10_000
MARKER = "rustapp-addon:"
CHEATING_BAN_REASON = "Чит"


def ban_request(key: int, pattern: str, sid: str, target_ip: str, reason: str) -> dict:
    body = {
        "steam_id": sid,
        "ban_ip_active": True,
        "ban_ip": target_ip,
        "reason": CHEATING_BAN_REASON,
        "proofs": [],
        "server_ids": [],
        "comment": f"{MARKER}{key}:{pattern} | {reason}",
        "destroy_buildings": False,
    }
    return {"bans": [body], "override_broadcast": True}


async def usable_ban(db: AsyncSession, project: int, ban: dict) -> bool:
    if (
        ban.get("computed_is_active") is not True
        or str(ban.get("reason", "")).strip().casefold() != CHEATING_BAN_REASON.casefold()
    ):
        return False
    marker = str(ban.get("comment", "")).partition(" | ")[0]
    query = select(Decision).where(
        Decision.project_id == project,
        Decision.steam_id == ban["steam_id"],
        Decision.state.in_(("sending", "confirmed")),
    )
    if marker.startswith(MARKER):
        parts = marker.removeprefix(MARKER).split(":")
        if len(parts) != 2 or not parts[0].isascii() or not parts[0].isdigit():
            return False
        decision = await db.scalar(query.where(Decision.id == int(parts[0])))
        if decision is None or decision.primary_pattern != parts[1]:
            return False
    else:
        # An edited panel comment must not turn a registration-derived ban into a manual seed.
        decision = await db.scalar(query.where(Decision.external_id == ban["id"]))
    return decision is None or (
        decision.verdict != "false_positive"
        and decision.primary_pattern not in {"P01", "P02", "P18"}
        and has_ranged_evidence(
            decision.primary_pattern, decision.matches.get(decision.primary_pattern, {})
        )
    )


async def sync_bans(
    db: AsyncSession, client: RustAppClient, project: int, *, initial_pages: int = 1
) -> None:
    # On startup collect the most recent page. On recovery bridge the gap to the last known ID.
    last_seen = await db.scalar(
        select(ReferenceBan.ban_id)
        .where(ReferenceBan.project_id == project)
        .order_by(ReferenceBan.at.desc(), ReferenceBan.ban_id.desc())
        .limit(1)
    )
    page = 0
    until = now_ms()
    while True:
        data = await read(
            client,
            "/ban/browse",
            project_id=project,
            page=page,
            limit=50,
            sort_by="created",
            created_to=until,
        )
        rows = results(data, page=page)
        for ban in rows:
            if ban.get("project_id") != project or not is_player(ban.get("steam_id")):
                raise RustAppResponseError("Некорректная запись бана проекта")
        signed_date = PlayerData.responses["details"]["payload"]["player"]["steam_data"][
            "signed_at"
        ]
        stored = (
            {
                record.ban_id: (record, signed_at)
                for record, signed_at in (
                    await db.execute(
                        select(ReferenceBan, signed_date)
                        .outerjoin(
                            PlayerData,
                            (PlayerData.project_id == ReferenceBan.project_id)
                            & (PlayerData.steam_id == ReferenceBan.steam_id),
                        )
                        .where(
                            ReferenceBan.project_id == project,
                            ReferenceBan.ban_id.in_([ban["id"] for ban in rows]),
                        )
                    )
                )
            }
            if rows
            else {}
        )
        for ban in rows:
            existing, cached_date = stored.get(ban["id"], (None, None))
            if type(cached_date) is not int or cached_date <= 0:
                cached_date = None
            if existing and existing.payload == ban:
                if existing.eligible and existing.signed_at is None:
                    existing.signed_at = cached_date
                continue
            eligible = await usable_ban(db, project, ban)
            signed_at = server = None
            pirate = False
            if eligible:
                sid = ban["steam_id"]
                presence = await db.get(PlayerPresence, (project, sid))
                sessions = await known_sessions(db, project, sid, presence, until)
                if existing is None:
                    cached_date = await db.scalar(
                        select(signed_date).where(
                            PlayerData.project_id == project, PlayerData.steam_id == sid
                        )
                    )
                signed_at = cached_date if type(cached_date) is int and cached_date > 0 else None
                try:
                    if (
                        signed_at is None
                        and presence is not None
                        and presence.status == "online"
                        and not await whitelisted(db, project, sid)
                    ):
                        profile, details = await fetch_profile(client, project, sid)
                        signed_at = profile.signed_at
                        await cache_profile(db, project, sid, details)
                except PlayerNotOnline:
                    pass
                except RustAppHTTPError as exc:
                    if exc.status_code not in (404, 422):
                        raise
                prior = [
                    session
                    for session in sessions
                    if 0 <= ban["created_at"] - session.connected_at <= 30 * 1440 * MINUTE
                    and (not ban.get("server_ids") or session.server_id in ban["server_ids"])
                ]
                if prior:
                    server = prior[-1].server_id
                    pirate = prior[-1].is_license is False
            values = dict(
                project_id=project,
                ban_id=ban["id"],
                steam_id=ban["steam_id"],
                at=ban["created_at"],
                signed_at=signed_at,
                server_id=server,
                pirated=pirate,
                eligible=eligible,
                payload=ban,
            )
            stmt = insert(ReferenceBan).values(**values)
            await db.execute(
                stmt.on_conflict_do_update(
                    index_elements=["project_id", "ban_id"],
                    set_={
                        column: value
                        for column, value in values.items()
                        if column not in {"project_id", "ban_id"}
                    },
                )
            )
        if (
            (last_seen is None and page + 1 >= initial_pages)
            or len(rows) < 50
            or any(ban["id"] == last_seen for ban in rows)
        ):
            return
        page += 1


async def player_bans(
    db: AsyncSession, client: RustAppClient, project: int, sid: str
) -> AsyncIterator[dict]:
    params = dict(project_id=project, steam_id=sid, sort_by="created", limit=50)
    page = 0
    while True:
        data = await read(client, "/ban/browse", page=page, **params)
        rows = results(data, page=page)
        if any(ban.get("project_id") != project or ban.get("steam_id") != sid for ban in rows):
            raise RustAppResponseError("Несовпадение владельца бана")
        await archive(db, project, sid, f"ban-history:{page}", data)
        for ban in rows:
            yield ban
        if len(rows) < 50:
            return
        page += 1


async def valid_reference(
    db: AsyncSession, client: RustAppClient, project: int, pattern: str, evidence: dict
) -> int | None:
    ids = [ban["id"] for ban in evidence["bans"]] if pattern == "P02" else evidence["prior_bans"]
    for ban_id in ids:
        known = await db.get(ReferenceBan, (project, ban_id))
        if known is not None and await whitelisted(db, project, known.steam_id):
            continue
        rows = results(
            await read(
                client,
                "/ban/browse",
                page=0,
                limit=1,
                project_id=project,
                **{"ban_ids[]": ban_id},
                sort_by="created",
            )
        )
        for ban in rows:
            if ban.get("id") == ban_id and ban.get("project_id") == project:
                if await usable_ban(db, project, ban):
                    return ban_id
    return None


def covers_requested_ban(ban: dict, expected_ip: str) -> bool:
    if (
        ban.get("computed_is_active") is not True
        or ban.get("server_ids") != []
        or ban.get("expired_at") is not None
        or ban.get("ban_ip_active") is not True
        or not isinstance(ban.get("ban_ip"), str)
    ):
        return False
    try:
        return str(ip_address(ban["ban_ip"])) == expected_ip
    except ValueError:
        return False


def cancel_ban(row: Decision, outcome: str, **details: object) -> None:
    row.eligibility = {"checked_at": now_ms(), "outcome": outcome, **details}
    row.state = "cancelled"
    logger.info("Бан не отправлен | решение=%s исход=%s", row.id, outcome)


async def recent_ban_profile(
    db: AsyncSession, row: Decision, current: PlayerPresence, now: int
) -> tuple[Profile, dict, int] | None:
    if current.server_id != row.server_id or current.is_pirated is not True:
        return None
    # The profile and timer must be from the SAME response and WebSocket session.
    sample = (
        await db.execute(
            select(PlayerData.responses["details"], PlayerPlaytime.live_checked_at)
            .join_from(
                PlayerData,
                PlayerPlaytime,
                (PlayerPlaytime.project_id == PlayerData.project_id)
                & (PlayerPlaytime.steam_id == PlayerData.steam_id),
            )
            .where(
                PlayerData.project_id == row.project_id,
                PlayerData.steam_id == row.steam_id,
                PlayerPlaytime.live_server_id == row.server_id,
                PlayerPlaytime.live_session_key == row.connected_at,
                PlayerPlaytime.live_checked_at.between(now - PROFILE_TTL_MS, now),
            )
        )
    ).one_or_none()
    if sample is None:
        return None
    entry, observed_at = sample
    if not isinstance(entry, dict) or entry.get("observed_at") != observed_at:
        return None
    details = entry.get("payload")
    if not isinstance(details, dict):
        return None
    try:
        profile = Profile.model_validate(details.get("player"))
    except ValidationError:
        return None
    if (
        profile.project_id != row.project_id
        or profile.steam_id != row.steam_id
        or profile.status != "online"
        or profile.server_id != row.server_id
        or profile.last_no_license is not True
        or not profile.ip
        or check_live_playtime(details, observed_at, current)[0] is None
    ):
        return None
    return profile, details, observed_at


def defer_session_check(row: Decision, diagnostic: str) -> None:
    now = now_ms()
    attempts = (row.eligibility or {}).get("session_attempts", 0) + 1
    delay = (10, 30, 60)[min(attempts, 3) - 1]
    row.eligibility = {
        "checked_at": now,
        "outcome": "session_unavailable",
        "diagnostic": diagnostic,
        "session_attempts": attempts,
        "retry_at": now + delay * 1000,
    }
    logger.info(
        "Бан отложен: %s | решение=%s попытка=%s повтор через %s с",
        diagnostic,
        row.id,
        attempts,
        delay,
    )


async def deliver(
    sessions: async_sessionmaker[AsyncSession],
    client: RustAppClient,
    project: int,
    settings: ModerationSettings,
) -> None:
    async with sessions.begin() as db:
        if not await autoban_enabled(db, project) or not await presence_is_current(
            db, project, now_ms()
        ):
            return
        other = aliased(Decision)
        unresolved = (
            select(other.id)
            .where(
                other.project_id == Decision.project_id,
                other.steam_id == Decision.steam_id,
                other.state == "sending",
            )
            .exists()
        )
        row = await db.scalar(
            select(Decision)
            .where(
                Decision.project_id == project,
                Decision.server_id == settings.server_id,
                Decision.state == "pending",
                func.coalesce(Decision.eligibility["retry_at"].astext.cast(BigInteger), 0)
                <= now_ms(),
                ~unresolved,
                ~player_is_afk(Decision.project_id, Decision.steam_id),
            )
            .order_by(Decision.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if row is None:
            return
        sid = row.steam_id
        key = row.id
        if row.verdict in ("false_positive", "inconclusive"):
            cancel_ban(row, "review_rejected")
            return
        if await whitelisted(db, project, sid, lock=True):
            cancel_ban(row, "whitelisted")
            return
        current = await db.get(PlayerPresence, (project, sid))
        if current is None or current.status != "online" or current.session_key != row.connected_at:
            cancel_ban(row, "session_changed")
            return
        now = now_ms()
        if await cached_project_ms(db, project, sid, now) >= WHITELIST_PLAYTIME_MS:
            await whitelist_for_playtime(db, project, sid)
            cancel_ban(row, "protected")
            return
        cached = await recent_ban_profile(db, row, current, now)
        if cached is None:
            profile_observed_at = time_ns()
            profile, details = await fetch_profile(client, project, sid)
            hours_observed_at = now_ms()
            await cache_profile(db, project, sid, details)
        else:
            profile, details, hours_observed_at = cached
            profile_observed_at = hours_observed_at * 1_000_000
        if profile.last_no_license is not True:
            cancel_ban(row, "client_unconfirmed")
            return
        if profile.server_id != row.server_id:
            cancel_ban(row, "server_changed")
            return
        if profile.status == "afk":
            await save_presence(db, project, {sid: "afk"}, profile_observed_at)
            return
        if profile.status != "online":
            cancel_ban(row, "session_changed")
            return
        live, diagnostic = check_live_playtime(details, hours_observed_at, current)
        if live is None:
            defer_session_check(row, diagnostic)
            return
        rules = await project_patterns(db, project, settings.patterns)
        allowed = {
            code: match
            for code, match in row.matches.items()
            if getattr(rules, code).action == "ban"
            and current_match(code, match, rules)
        }
        if "P01" not in allowed:
            allowed.pop("P02", None)
        blockers = []
        codes = iter(PRIORITY)

        async def next_candidate() -> tuple[str, int | None] | None:
            for code in codes:
                if code not in allowed or code == "P01":
                    continue
                if code == "P18" and profile.signed_at != allowed[code]["evidence"]["signed_at"]:
                    blockers.append("profile_changed")
                    continue
                if code == "P11":
                    if live.started_at != allowed[code]["evidence"].get("session_started_at"):
                        blockers.append("session_changed")
                        continue
                    if now_ms() - live.started_at >= settings.patterns.P11.session_minutes * MINUTE:
                        blockers.append("report_session_expired")
                        continue
                if code == "P13" and (
                    not profile.private_without_date
                    or not matches_network(profile.network, settings.patterns.P13)
                ):
                    blockers.append("profile_changed")
                    continue
                reference_ban_id = None
                if code in {"P02", "P04"}:
                    reference_ban_id = await valid_reference(
                        db, client, project, code, allowed[code]["evidence"]
                    )
                    if reference_ban_id is None:
                        blockers.append("reference_ban_unavailable")
                        continue
                return code, reference_ban_id
            return None

        candidate = await next_candidate()
        if candidate is None:
            stale = any(
                not current_match(code, match, rules)
                for code, match in row.matches.items()
            )
            if stale:
                row.state = "recorded"
            else:
                cancel_ban(row, blockers[0] if blockers else "no_ban_rule")
            return
        pattern, reference_ban_id = candidate
        row.primary_pattern = pattern
        row.reference_ban_id = reference_ban_id
        reason = describe(pattern, allowed[pattern], reference_ban_id=reference_ban_id)
        try:
            target_ip = str(ip_address(profile.ip))
        except ValueError:
            target_ip = None
        if target_ip is None:
            row.state = "failed"
            logger.error(
                "Бан не отправлен: у текущей сессии нет корректного IP | решение=%s "
                "SteamID=%s проект=%s паттерн=%s | %s",
                key,
                sid,
                project,
                pattern,
                reason,
            )
            return
        async for ban in player_bans(db, client, project, sid):
            if covers_requested_ban(ban, target_ip):
                row.state = "superseded"
                row.external_id = ban["id"]
                logger.info(
                    "Уже действует бессрочный бан по SteamID и IP на всём проекте | "
                    "бан=%s решение=%s SteamID=%s паттерн=%s | %s",
                    ban["id"],
                    key,
                    sid,
                    pattern,
                    reason,
                )
                return
        if settings.protect_teamed_players and not verify_solo_player(row, details["player"]):
            return
        if settings.require_positive_kd:
            first_blocker = None
            while pattern in KILL_PATTERNS:
                blocker = await ban_kd_blocker(client, row, pattern, allowed[pattern])
                if blocker is None:
                    break
                if first_blocker is None:
                    first_blocker = blocker
                alternative = await next_candidate()
                if alternative is None:
                    cancel_ban(row, **first_blocker)
                    return
                pattern, reference_ban_id = alternative
            if pattern != row.primary_pattern:
                logger.info(
                    "Модерация: выбрано другое основание после проверки K/D | "
                    "решение=%s было=%s выбрано=%s",
                    key,
                    row.primary_pattern,
                    pattern,
                )
                row.primary_pattern = pattern
                row.reference_ban_id = reference_ban_id
                reason = describe(pattern, allowed[pattern], reference_ban_id=reference_ban_id)
        # Ban history pagination can outlive a session. Refresh the client identity again
        # if the earlier profile is no longer recent, before claiming the decision.
        if time_ns() - profile_observed_at > PROFILE_TTL_MS * 1_000_000:
            profile, details = await fetch_profile(client, project, sid)
            hours_observed_at = now_ms()
            if (
                await cache_profile(db, project, sid, details)
                or profile.last_no_license is not True
                or profile.server_id != row.server_id
                or profile.status != "online"
                or profile.ip != target_ip
            ):
                cancel_ban(row, "profile_changed")
                return
            if settings.protect_teamed_players and not verify_solo_player(row, details["player"]):
                return
            refreshed, diagnostic = check_live_playtime(details, hours_observed_at, current)
            if refreshed is None:
                defer_session_check(row, diagnostic)
                return
            if refreshed.started_at != live.started_at:
                cancel_ban(row, "session_changed")
                return
            live = refreshed
        if pattern == "P18" and profile.signed_at != allowed[pattern]["evidence"]["signed_at"]:
            cancel_ban(row, "profile_changed")
            return
        if pattern == "P13" and (
            not profile.private_without_date
            or not matches_network(profile.network, settings.patterns.P13)
        ):
            return
        if not await verify_ban_hours(db, client, row, live):
            return
        row.ban_ip = target_ip
        body = ban_request(key, pattern, sid, target_ip, reason)
    # Commit the claim before sending so ambiguous PUTs stay available for reconciliation.
    async with sessions.begin() as db:
        if not await claim_ban(db, project, key, pattern, target_ip):
            return
    try:
        async with sessions.begin() as db:
            enabled = await autoban_enabled(db, project, lock=True)
            trusted = await whitelisted(db, project, sid, lock=True)
            claimed = await db.get(Decision, key, with_for_update=True)
            if claimed.state != "sending":
                return
            if not enabled:
                claimed.state = "pending"
                return
            if pattern == "P02":
                # The settings row is now locked until the PUT completes. A change during
                # RustApp preflight must not dispatch the previously selected reference.
                latest = await project_patterns(db, project, settings.patterns)
                if latest.P01 != rules.P01 or claimed.matches.get("P01") != allowed["P01"]:
                    claimed.state = "pending"
                    return
            if trusted or claimed.verdict in ("false_positive", "inconclusive"):
                cancel_ban(claimed, "whitelisted" if trusted else "review_rejected")
                return
            presence = await db.get(PlayerPresence, (project, sid))
            if presence is None or presence.session_key != claimed.connected_at:
                cancel_ban(claimed, "session_changed")
                return
            if (
                presence.status != "online"
                or presence.server_id != claimed.server_id
                or presence.is_pirated is not True
                or not await presence_is_current(db, project, now_ms())
            ):
                claimed.state = "pending"
                return
            if not hours_proof_is_current(claimed.eligibility, now_ms()):
                claimed.state = "pending"
                return
            if pattern == "P11" and (
                live.started_at != allowed[pattern]["evidence"].get("session_started_at")
                or now_ms() - live.started_at >= settings.patterns.P11.session_minutes * MINUTE
            ):
                claimed.state = "pending"
                return
            logger.info(
                "Отправка бессрочного бана на все серверы проекта по SteamID и IP | "
                "решение=%s SteamID=%s проект=%s паттерн=%s | %s",
                key,
                sid,
                project,
                pattern,
                reason,
            )
            await client.put_player_ban(sid, body)
    except (PlayerNotOnline, RustAppRequestNotSent):
        async with sessions.begin() as db:
            claimed = await db.get(Decision, key, with_for_update=True)
            if claimed.state == "sending":
                claimed.state = "pending"
        raise
    except RustAppTransportError:
        logger.warning(
            "Результат отправки неизвестен, ожидаем сверки | решение=%s SteamID=%s паттерн=%s | %s",
            key,
            sid,
            pattern,
            reason,
        )
        raise
    except RustAppHTTPError as exc:
        logger.warning(
            "RustApp вернул HTTP %s при отправке бана | решение=%s SteamID=%s паттерн=%s | %s",
            exc.status_code,
            key,
            sid,
            pattern,
            reason,
        )
        if exc.status_code in (400, 401, 403, 404, 422, 429):
            async with sessions.begin() as db:
                claimed = await db.get(Decision, key, with_for_update=True)
                if claimed.state == "sending":
                    claimed.state = "pending" if exc.status_code == 429 else "failed"
        raise


async def reconcile(
    db: AsyncSession,
    client: RustAppClient,
    project: int,
    server: int,
    *,
    cached_only: bool = False,
) -> set[int]:
    sending = await db.scalars(
        select(Decision)
        .where(
            Decision.project_id == project,
            Decision.server_id == server,
            Decision.state == "sending",
        )
        .order_by(Decision.id)
    )
    needs_project_sync: set[int] = set()
    for row in sending:
        marker = f"{MARKER}{row.id}:{row.primary_pattern}"
        ban = await db.scalar(
            select(ReferenceBan.payload)
            .where(
                ReferenceBan.project_id == project,
                ReferenceBan.steam_id == row.steam_id,
                func.split_part(ReferenceBan.payload["comment"].astext, " | ", 1) == marker,
            )
            .order_by(ReferenceBan.at.desc())
            .limit(1)
        )
        if ban is None:
            presence = await db.get(PlayerPresence, (project, row.steam_id))
            query_player = (
                not cached_only
                and presence is not None
                and presence.status == "online"
                and await presence_is_current(db, project, now_ms())
                and not await whitelisted(db, project, row.steam_id, lock=True)
            )
            if not query_player:
                needs_project_sync.add(row.id)
                continue
            try:
                async with aclosing(player_bans(db, client, project, row.steam_id)) as candidates:
                    async for candidate in candidates:
                        if str(candidate.get("comment", "")).partition(" | ")[0] == marker:
                            ban = candidate
                            break
            except PlayerNotOnline:
                needs_project_sync.add(row.id)
            if ban is None:
                continue
        row.external_id = ban["id"]
        reason = describe(
            row.primary_pattern,
            row.matches[row.primary_pattern],
            reference_ban_id=row.reference_ban_id,
        )
        notice = None
        if row.primary_pattern == MANUAL_KD:
            notice_id = row.matches[MANUAL_KD]["evidence"]["notice_id"]
            notice = await db.get(TelegramKDNotice, notice_id, with_for_update=True)
            if notice:
                # The confirmed notification below supersedes any queued progress update.
                notice.reply = None
        if row.ban_ip is not None and not covers_requested_ban(ban, row.ban_ip):
            if notice:
                notice.reply = f"Параметры бана №{row.external_id} не совпали. Проверьте RustApp."
            row.state = "failed"
            logger.error(
                "Параметры бана в RustApp расходятся с запросом | бан=%s "
                "решение=%s SteamID=%s паттерн=%s | %s",
                row.external_id,
                row.id,
                row.steam_id,
                row.primary_pattern,
                reason,
            )
            continue
        row.state = "confirmed"
        await db.execute(
            insert(TelegramBanNotification)
            .from_select(
                ["decision_id", "chat_id", "subscription_at"],
                select(
                    literal(row.id),
                    TelegramSubscription.chat_id,
                    TelegramSubscription.subscribed_at,
                ),
            )
            .on_conflict_do_nothing()
        )
        logger.info(
            "Блокировка подтверждена RustApp | бан=%s решение=%s SteamID=%s "
            "проект=%s паттерн=%s | %s",
            row.external_id,
            row.id,
            row.steam_id,
            project,
            row.primary_pattern,
            reason,
        )
    return needs_project_sync
