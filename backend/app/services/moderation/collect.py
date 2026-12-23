import logging
from dataclasses import replace
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.rustapp.client import RustAppClient
from app.clients.rustapp.exceptions import RustAppHTTPError, RustAppResponseError
from app.clients.rustapp.moderation import Profile, parse_cheat_report, parse_kill, read, results
from app.core.config import ModerationSettings
from app.crud.moderation import archive, now_ms, reference_bans, save_decision, save_kill
from app.crud.moderation_control import player_poll_seconds, project_patterns
from app.crud.player_data import known_sessions, save_ip, save_reports
from app.crud.players import upsert_player_client_kinds, whitelist_for_playtime, whitelisted
from app.crud.presence import PRESENT, observe_server, presence_is_current
from app.models import (
    CollectionJob,
    CombatKill,
    ObservedPlay,
    Player,
    PlayerData,
    PlayerPlaytime,
    PlayerPresence,
    PlayerReport,
    ReferenceBan,
)
from app.services.moderation.eligibility import annual_ms, cached_project_ms
from app.services.moderation.evaluate import evaluate
from app.services.moderation.facts import MINUTE, Facts, Kill, Session
from app.services.moderation.kd_alerts import queue_kd_cards, queue_registration_cards
from app.services.moderation.kill_feed import PAGE_LIMIT, update_coverage
from app.services.moderation.patterns.private_profile_location import matches_network
from app.services.moderation.playtime import (
    WHITELIST_PLAYTIME_MS,
    YEAR_MS,
    LivePlaytime,
    live_playtime,
)
from app.services.research.playtime import (
    DAY,
    HOUR,
    cache_days,
    daily_playtime,
    save_annual,
    save_live_playtime,
)

logger = logging.getLogger(__name__)

JOIN_DATA_TTL = 10 * MINUTE
PLAYTIME_RETRY_MS = 15 * MINUTE


async def fetch_profile(
    client: RustAppClient, project: int, sid: str, *, afk_since: int | None = None
) -> tuple[Profile, dict]:
    extensions = {"afk_profile_since": afk_since} if afk_since is not None else None
    data = await read(client, f"/players/{sid}/details", extensions=extensions)
    profile = Profile.model_validate(data["player"])
    if profile.project_id != project or profile.steam_id != sid:
        raise RustAppResponseError("Получен профиль другого игрока или проекта")
    return profile, data


async def whitelisted_online_kills(
    db: AsyncSession, session: Session, kills: tuple[Kill, ...], start: int, end: int
) -> frozenset[int]:
    early = [kill for kill in kills if start <= kill.created_at < end]
    if not early:
        return frozenset()
    project, server = session.project_id, session.server_id
    victims = {kill.victim for kill in early}
    trusted = set(
        await db.scalars(
            select(Player.steam_id).where(
                Player.project_id == project,
                Player.steam_id.in_(victims),
                Player.is_whitelisted,
            )
        )
    )
    if not trusted:
        return frozenset()
    spans = [
        (row.steam_id, row.started_at, row.ended_at)
        for row in await db.scalars(
            select(ObservedPlay).where(
                ObservedPlay.project_id == project,
                ObservedPlay.server_id == server,
                ObservedPlay.steam_id.in_(trusted),
                ObservedPlay.started_at < end,
                ObservedPlay.ended_at > start,
            )
        )
    ]
    spans.extend(
        (row.steam_id, row.server_since, end)
        for row in await db.scalars(
            select(PlayerPresence).where(
                PlayerPresence.project_id == project,
                PlayerPresence.server_id == server,
                PlayerPresence.steam_id.in_(trusted),
                PlayerPresence.status.in_(PRESENT),
                PlayerPresence.server_since < end,
            )
        )
    )
    return frozenset(
        kill.id
        for kill in early
        if any(
            steam_id == kill.victim and begin <= kill.created_at < finish
            for steam_id, begin, finish in spans
        )
    )


async def cache_profile(db: AsyncSession, project: int, sid: str, data: dict) -> bool:
    observed_at = await archive(db, project, sid, "details", data)
    live = live_playtime(data, observed_at)
    if live is not None:
        presence = await db.get(PlayerPresence, (project, sid), populate_existing=True)
        if presence is not None and live.matches(presence):
            await save_live_playtime(db, project, sid, live, presence)
    raw_player = data["player"]
    signed_at = (raw_player.get("steam_data") or {}).get("signed_at")
    if type(signed_at) is int and signed_at > 0:
        await db.execute(
            update(ReferenceBan)
            .where(
                ReferenceBan.project_id == project,
                ReferenceBan.steam_id == sid,
                ReferenceBan.eligible,
                ReferenceBan.signed_at.is_(None),
            )
            .values(signed_at=signed_at)
        )
    await save_ip(
        db,
        project,
        sid,
        raw_player.get("ip"),
        raw_player.get("last_online_at") or now_ms(),
        raw_player.get("ip_details") or {},
    )
    if raw_player.get("last_no_license") is not False:
        return False
    await upsert_player_client_kinds(
        db, project_id=project, client_kinds={sid: "licensed"}, observed_at=datetime.now(UTC)
    )
    return True


async def screen_playtime(
    db: AsyncSession, client: RustAppClient, job: CollectionJob, live: LivePlaytime | None
) -> int:
    project, sid, end = job.project_id, job.steam_id, now_ms()
    start = end - YEAR_MS + 1
    cutoff = live.started_at - 1 if live else end
    measured = live.within_year(end) if live else 0
    cached_history = await cached_project_ms(db, project, sid, end, before=cutoff + 1)
    if live is not None:
        cached = await db.get(PlayerPlaytime, (project, sid))
        if (
            cached is not None
            and cached.annual_ms is not None
            and cached.annual_checked_at is not None
            and (cached.annual_before or cached.annual_checked_at) <= live.started_at
        ):
            # At most the elapsed time can move out of the old rolling window.
            cached_history = max(
                cached_history, cached.annual_ms - max(0, end - cached.annual_checked_at)
            )
    confirmed = cached_history + measured
    if confirmed >= WHITELIST_PLAYTIME_MS:
        return confirmed
    params = {"time_from": start, "time_to": cutoff}
    delay = PLAYTIME_RETRY_MS
    if live is not None:
        delay = min(delay, max(1000, WHITELIST_PLAYTIME_MS - confirmed))
    job.playtime_due_at = end + delay
    try:
        payload = await read(client, f"/players/{sid}/stats", **params)
    except RustAppHTTPError as exc:
        if exc.status_code not in (400, 404, 422):
            raise
        await archive(db, project, sid, "stats", {"http_status": exc.status_code}, params=params)
        return confirmed

    observed = now_ms()
    await archive(db, project, sid, "stats", payload, params=params)
    try:
        await cache_days(db, project, sid, payload, params, observed)
    except RustAppResponseError:
        logger.debug("Статистика без подтверждённых дневных часов | SteamID=%s", sid)
        return confirmed
    try:
        history = annual_ms(payload, sid, start, cutoff)
    except RustAppResponseError:
        # Dated hours inside the requested window can already prove the protection threshold.
        history = sum(
            duration
            for day, duration in daily_playtime(payload, sid).items()
            if start <= day and day + DAY <= cutoff + 1
        )
    else:
        await save_annual(db, project, sid, history, end, before=live.started_at if live else None)
        # The expected crossing schedules a refresh. Only a RustApp reply can confirm it.
        job.playtime_due_at = end + max(1000, WHITELIST_PLAYTIME_MS - history - measured)
    return max(confirmed, history + measured)


async def collect(
    db: AsyncSession, client: RustAppClient, job: CollectionJob, settings: ModerationSettings
) -> None:
    project, sid = job.project_id, job.steam_id
    if await whitelisted(db, project, sid, lock=True):
        job.due_at = None
        job.report_pending = False
        logger.debug("Модерация: пропуск по белому списку | SteamID=%s", sid)
        return

    now = now_ms()
    if not await presence_is_current(db, project, now):
        return
    presence = await db.get(PlayerPresence, (project, sid))
    if presence is None or presence.active_since is None:
        awaiting_entry = presence is None or presence.status in ("joining", None)
        job.due_at = (
            now + await player_poll_seconds(db, project) * 1000
            if awaiting_entry and now - job.requested_at < 5 * MINUTE
            else None
        )
        return
    if presence.status != "online":
        return
    active_since = presence.active_since
    job.report_pending = False
    previous = job.collected_at
    fresh = previous is None or job.requested_at > previous or active_since > previous
    if await cached_project_ms(db, project, sid, now) >= WHITELIST_PLAYTIME_MS:
        await whitelist_for_playtime(db, project, sid)
        logger.info("Белый список по сохранённым дням RustApp | SteamID=%s", sid)
        job.collected_at, job.due_at, job.playtime_due_at = now, None, None
        return
    player_data = await db.get(PlayerData, (project, sid))
    cached = player_data.responses if player_data else {}

    def needs_refresh(source: str) -> bool:
        return now - cached.get(source, {}).get("observed_at", 0) >= JOIN_DATA_TTL

    # The connection timer and client identity change independently of annual stats.
    observed_profile_at = now_ms()
    profile, data = await fetch_profile(client, project, sid)
    if await cache_profile(db, project, sid, data):
        job.collected_at, job.due_at = now, None
        logger.info("Белый список: добавлен игрок по лицензии из профиля | SteamID=%s", sid)
        return
    live = live_playtime(data, now_ms())
    if live is not None and not live.matches(presence):
        live = None
    check_playtime = fresh or job.playtime_due_at is None or job.playtime_due_at <= now
    if check_playtime:
        confirmed = await screen_playtime(db, client, job, live)
        if confirmed >= WHITELIST_PLAYTIME_MS:
            await whitelist_for_playtime(db, project, sid)
            job.collected_at, job.due_at, job.playtime_due_at = now_ms(), None, None
            logger.info(
                "Белый список по часам RustApp | SteamID=%s часы от %.2f", sid, confirmed / HOUR
            )
            return
    now = now_ms()
    base = f"/players/{sid}/"
    for source, params in (
        ("checks", {"page": 0, "limit": 1}),
        ("reports", {"page": 0, "limit": 20, "variant": "received"}),
        ("ip-history", {"page": 0, "limit": 20}),
    ):
        if (not fresh and source != "reports") or not needs_refresh(source):
            continue
        try:
            payload = await read(client, base + source, **params)
        except RustAppHTTPError as exc:
            if exc.status_code not in (400, 404, 422):
                raise
            await archive(db, project, sid, source, {"http_status": exc.status_code})
            continue
        if source == "checks":
            count = payload.get("total")
            if type(count) is not int or count < 0:
                raise RustAppResponseError("Отсутствует число проверок")
            payload = {"total": count}
        if source == "ip-history":
            payload = {
                **payload,
                "results": [
                    address
                    for address in results(payload)
                    if address.get("project_id", project) == project
                    and address.get("steam_id", sid) == sid
                ],
            }
        await archive(db, project, sid, source, payload, params=params)
        if source == "reports":
            await save_reports(db, project, sid, results(payload))
        if source == "ip-history":
            for address in results(payload):
                await save_ip(
                    db,
                    project,
                    sid,
                    address.get("ip"),
                    address.get("last_seen_at") or address.get("created_at") or now,
                    address,
                )
    feed_start = now - 30 * 1440 * MINUTE
    data = await read(
        client,
        base + "kill-feed",
        page=0,
        limit=PAGE_LIMIT,
        time_from=feed_start,
        time_to=now,
    )
    await archive(
        db,
        project,
        sid,
        "kill-feed",
        data,
        params={
            "page": 0,
            "limit": PAGE_LIMIT,
            "time_from": feed_start,
            "time_to": now,
        },
    )
    rows = results(data)
    update_coverage(job, data, rows, start=feed_start, end=now)
    for row in rows:
        if row["project_id"] != project:
            raise RustAppResponseError("Получено событие другого проекта")
        if (kill := parse_kill(row, sid)) is not None:
            await save_kill(db, project, row["server_id"], sid, kill, row)

    job.collected_at = now
    job.due_at = now + await player_poll_seconds(db, project) * 1000
    presence = await db.get(
        PlayerPresence, (project, sid), populate_existing=True, with_for_update=True
    )
    if (
        presence is None
        or presence.active_since != active_since
        or presence.status != "online"
        or not await presence_is_current(db, project, now_ms())
    ):
        return
    if profile.status not in PRESENT:
        return
    if profile.server_id is not None:
        observe_server(
            db, presence, profile.server_id, profile.last_no_license, observed_profile_at
        )
    if (
        presence.active_since != active_since
        or presence.server_id != settings.server_id
        or presence.is_pirated is not True
    ):
        return
    current = Session(
        project_id=project,
        steam_id=sid,
        server_id=settings.server_id,
        connected_at=presence.session_key,
        joined_at=presence.joined_at,
        is_license=False,
    )
    start = active_since
    end = now
    rules = await project_patterns(db, project, settings.patterns)
    span = (
        max(
            rule.minutes
            for rule in (
                rules.P03,
                rules.P05,
                rules.P06,
                rules.P07,
                rules.P09,
                rules.P10,
                rules.P11,
                rules.P12,
                rules.P13,
                rules.P14,
                rules.P15,
                rules.P16,
                rules.P17,
            )
        )
        * MINUTE
    )
    lower = max(start, (previous or job.requested_at) - span)
    stored = await db.scalars(
        select(CombatKill)
        .where(
            CombatKill.project_id == project,
            CombatKill.steam_id == sid,
            CombatKill.server_id == current.server_id,
            CombatKill.at.between(lower, end),
        )
        .order_by(CombatKill.at, CombatKill.event_id)
    )
    kills = tuple(
        (
            parse_kill(record.payload, sid)
            if record.payload and "distinct_head_hits_only" not in record.facts
            else None
        )
        or Kill.model_validate(record.facts)
        for record in stored
    )
    reports = tuple(
        report
        for row in await db.scalars(
            select(PlayerReport)
            .where(
                PlayerReport.project_id == project,
                PlayerReport.steam_id == sid,
                PlayerReport.created_at.between(lower, end),
            )
            .order_by(PlayerReport.created_at, PlayerReport.report_id)
        )
        if (report := parse_cheat_report(row.payload, sid, current.server_id)) is not None
    )
    session_started = (
        live.started_at
        if live is not None and live.server_id == current.server_id and live.matches(presence)
        else None
    )
    joined = current.joined_at or session_started
    protected_kills = frozenset()
    if (
        joined is not None
        and profile.private_without_date
        and rules.P13.action != "off"
        and matches_network(profile.network, rules.P13)
    ):
        protected_kills = await whitelisted_online_kills(
            db, current, kills, joined, joined + rules.P13.whitelisted_minutes * MINUTE
        )
    first_join = (
        presence.joined_at is not None
        and presence.first_active_at == active_since
        and 0 <= presence.joined_at - profile.created_at <= 60 * MINUTE
    )
    if first_join:
        history = await known_sessions(db, project, sid, presence, now)
        first_join = not any(session.connected_at < active_since for session in history)
    references = await reference_bans(db, project, profile.signed_at, current, rules)
    facts = Facts(
        sid,
        current,
        profile.created_at,
        first_join,
        profile.signed_at,
        profile.private_without_date,
        start,
        kills,
        references,
        connection_observed=presence.connecting_at is not None,
        reports=reports,
        session_started_at=session_started,
        network=profile.network,
        whitelisted_online_kills=protected_kills,
    )
    # P18 and P19 also applies on reconnects and when Steam data appears after the initial poll.
    matches = evaluate(facts, rules, entry=True)
    covered_from = job.kill_feed_covered_from
    if covered_from is not None:
        covered_from = max(covered_from, lower)
    # Revisit the recent window after reconnects or late publication of a hit log.
    event_times = {kill.created_at for kill in kills if kill.created_at >= start}
    event_times.update(report.at for report in reports if report.at >= start)
    for at in sorted(event_times):
        covered = (
            covered_from
            if job.kill_feed_covered_through is not None and at <= job.kill_feed_covered_through
            else None
        )
        event_facts = replace(facts, at=at, kill_feed_covered_from=covered)
        for code, result in evaluate(event_facts, rules, entry=False).items():
            matches.setdefault(code, result)
    logger.debug(
        "Модерация: паттерны проверены | SteamID=%s убийств=%d совпадения=%s",
        sid,
        len(kills),
        ", ".join(sorted(matches)) or "нет",
    )
    await save_decision(db, current, matches, rules)
    # The archived feed trigger indexes deaths on flush, including this poll.
    await db.flush()
    await queue_registration_cards(db, current, now, matches)
    await queue_kd_cards(db, current, now)
