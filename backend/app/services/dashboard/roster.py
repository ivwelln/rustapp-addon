import re

from sqlalchemy import BigInteger, case, column, func, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    CollectionJob,
    CombatDeath,
    CombatKill,
    Player,
    PlayerData,
    PlayerPlaytime,
    PlayerPresence,
    PlayerReport,
)
from app.services.research.playtime import active_playtime, combined_playtime

DAY_MS = 24 * 60 * 60 * 1000
STEAM_AVATAR_HOSTS = (
    "avatars.akamai.steamstatic.com",
    "avatars.cloudflare.steamstatic.com",
    "avatars.steamstatic.com",
)
STEAM_AVATAR_URL = re.compile(
    rf"https://(?:{'|'.join(map(re.escape, STEAM_AVATAR_HOSTS))})/"
    r"[0-9a-f]{40}(?:_(?:medium|full))?\.jpg"
)


async def online_players(db: AsyncSession, project: int, now_ms: int) -> list[dict]:
    recent = now_ms - DAY_MS
    present = PlayerPresence.status.in_(("online", "afk"))

    def combat_counts(model: type[CombatKill] | type[CombatDeath]):
        return (
            select(model.steam_id, func.count().label("count"))
            .join(
                PlayerPresence,
                (PlayerPresence.project_id == model.project_id)
                & (PlayerPresence.steam_id == model.steam_id),
            )
            .where(model.project_id == project, model.at.between(recent, now_ms), present)
            .group_by(model.steam_id)
            .subquery()
        )

    research = table(
        "research_case_status",
        column("project_id"),
        column("steam_id"),
        column("status"),
        column("version"),
    )
    trained = (
        select(research.c.steam_id)
        .where(
            research.c.project_id == PlayerPresence.project_id,
            research.c.steam_id == PlayerPresence.steam_id,
            research.c.status == "ready",
            research.c.version == 1,
        )
        .exists()
    )
    kills = combat_counts(CombatKill)
    deaths = combat_counts(CombatDeath)

    overview = PlayerData.responses["browse-full"]
    details = PlayerData.responses["details"]
    latest_overview = func.coalesce(overview["observed_at"].astext.cast(BigInteger), 0)
    latest_details = func.coalesce(details["observed_at"].astext.cast(BigInteger), 0)
    browse_payload = overview["payload"]
    details_payload = details["payload"]["player"]

    def profile_field(*keys: str):
        browse_field, details_field = browse_payload, details_payload
        for key in keys:
            browse_field = browse_field[key]
            details_field = details_field[key]
        browse_text = func.nullif(browse_field.astext, "")
        details_text = func.nullif(details_field.astext, "")
        return case(
            (latest_details >= latest_overview, func.coalesce(details_text, browse_text)),
            else_=func.coalesce(browse_text, details_text),
        )

    name = profile_field("steam_name")
    trusted = func.coalesce(Player.is_whitelisted, False)
    use_annual = PlayerPlaytime.annual_checked_at.is_not(None) & (
        (PlayerPlaytime.project_days < 365)
        | (PlayerPlaytime.annual_checked_at >= func.coalesce(PlayerPlaytime.project_day_end, 0))
    )
    historical = case((use_annual, PlayerPlaytime.annual_ms), else_=PlayerPlaytime.project_ms)
    combined = combined_playtime(now_ms)
    live = active_playtime(now_ms)
    show_combined = combined.is_not(None) & (combined >= func.coalesce(historical, 0))
    last_feed_at = PlayerData.responses["kill-feed"]["observed_at"].astext.cast(BigInteger)
    known_zero = case((last_feed_at.between(recent, now_ms), 0))
    kill_count = func.coalesce(kills.c.count, known_zero)
    death_count = func.coalesce(deaths.c.count, known_zero)
    pirated = func.coalesce(PlayerPresence.is_pirated, Player.last_client_kind == "pirated", False)
    priority = func.coalesce(~trusted & pirated & (kill_count > 5) & (death_count < 2), False)
    reports = PlayerData.responses["reports"]["payload"]
    stored_reports = (
        select(func.count())
        .select_from(PlayerReport)
        .where(
            PlayerReport.project_id == PlayerPresence.project_id,
            PlayerReport.steam_id == PlayerPresence.steam_id,
        )
        .correlate(PlayerPresence)
        .scalar_subquery()
    )
    rows = (
        await db.execute(
            select(
                PlayerPresence.steam_id,
                PlayerPresence.status,
                trusted.label("trusted"),
                Player.whitelist_reason,
                priority.label("priority"),
                trained.label("trained"),
                func.greatest(CollectionJob.collected_at, last_feed_at).label("checked_at"),
                name.label("name"),
                profile_field("steam_avatar").label("steam_avatar"),
                profile_field("steam_data", "avatar_medium_url").label("steam_avatar_medium"),
                reports["total"].label("report_total"),
                reports.has_key("results").label("reports_fetched"),
                stored_reports.label("stored_reports"),
                profile_field("ip_details", "provider").label("provider"),
                profile_field("ip_details", "country_code").label("country_code"),
                profile_field("ip_details", "country_name").label("country_name"),
                kill_count.label("kills"),
                death_count.label("deaths"),
                func.greatest(historical, combined).label("project_played_ms"),
                case(
                    (use_annual & PlayerPlaytime.annual_before.is_(None), 365),
                    else_=PlayerPlaytime.project_days,
                ).label("playtime_days"),
                (show_combined | (use_annual & PlayerPlaytime.annual_before.is_not(None))).label(
                    "playtime_lower_bound"
                ),
                live.label("active_session_ms"),
                PlayerPlaytime.live_checked_at.label("session_checked_at"),
                case(
                    (
                        latest_details == PlayerPlaytime.live_checked_at,
                        details["payload"]["entity"]["seconds_connected"],
                    ),
                ).label("seconds_connected"),
                case(
                    (show_combined, PlayerPlaytime.live_checked_at),
                    (use_annual, PlayerPlaytime.annual_checked_at),
                    else_=PlayerPlaytime.project_day_end,
                ).label("playtime_as_of"),
            )
            .select_from(PlayerPresence)
            .outerjoin(
                Player,
                (Player.project_id == PlayerPresence.project_id)
                & (Player.steam_id == PlayerPresence.steam_id),
            )
            .outerjoin(
                PlayerData,
                (PlayerData.project_id == PlayerPresence.project_id)
                & (PlayerData.steam_id == PlayerPresence.steam_id),
            )
            .outerjoin(
                CollectionJob,
                (CollectionJob.project_id == PlayerPresence.project_id)
                & (CollectionJob.steam_id == PlayerPresence.steam_id),
            )
            .outerjoin(
                PlayerPlaytime,
                (PlayerPlaytime.project_id == PlayerPresence.project_id)
                & (PlayerPlaytime.steam_id == PlayerPresence.steam_id),
            )
            .outerjoin(kills, kills.c.steam_id == PlayerPresence.steam_id)
            .outerjoin(deaths, deaths.c.steam_id == PlayerPresence.steam_id)
            .where(PlayerPresence.project_id == project, present)
            .order_by(
                priority.desc(),
                trusted,
                func.lower(name).asc().nulls_last(),
                PlayerPresence.steam_id,
            )
        )
    ).mappings()
    players = []
    for row in rows:
        player = dict(row)
        # Never show a previous connection's timer. A newer incomplete profile
        # does not erase the last verified sample from this connection.
        if player["active_session_ms"] is None:
            player["seconds_connected"] = player["session_checked_at"] = None
        elif type(player["seconds_connected"]) is not int:
            player["seconds_connected"] = player["active_session_ms"] // 1000
        avatars = (player.pop("steam_avatar"), player.pop("steam_avatar_medium"))
        player["avatar_url"] = next(
            (url for url in avatars if url and STEAM_AVATAR_URL.fullmatch(url)), None
        )
        total = player.pop("report_total")
        stored = player.pop("stored_reports")
        fetched = player.pop("reports_fetched")
        if type(total) is int and total >= 0:
            player["reports"] = total
        else:
            player["reports"] = stored if stored or fetched else None
        players.append(player)
    return players
