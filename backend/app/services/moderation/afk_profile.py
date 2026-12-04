import logging
from dataclasses import dataclass

from sqlalchemy import BigInteger, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.rustapp.client import RustAppClient
from app.clients.rustapp.exceptions import RustAppHTTPError
from app.crud.moderation import now_ms
from app.crud.player_data import save_response
from app.crud.presence import PRESENT, observe_server
from app.models import PlayerData, PlayerPresence
from app.services.moderation.collect import cache_profile, fetch_profile

logger = logging.getLogger(__name__)

AFK_PROFILE_SOURCE = "afk-profile"
AFK_PROFILE_DELAY_MS = 10_000
AFK_PROFILE_RETRY_MS = 90_000
AFK_PROFILE_ATTEMPTS = 2


@dataclass(frozen=True)
class AfkProfileJob:
    steam_id: str
    active_since: int
    attempts: int


async def claim_afk_profile(db: AsyncSession, project: int, now: int) -> AfkProfileJob | None:
    responses = PlayerData.responses
    attempt = responses[AFK_PROFILE_SOURCE]
    attempted_at = func.coalesce(attempt["observed_at"].astext.cast(BigInteger), 0)
    attempts = func.coalesce(attempt["payload"]["attempts"].astext.cast(BigInteger), 0)
    new_session = attempted_at < PlayerPresence.active_since
    result = (
        await db.execute(
            select(PlayerPresence.steam_id, PlayerPresence.active_since, new_session, attempts)
            .outerjoin(
                PlayerData,
                (PlayerData.project_id == PlayerPresence.project_id)
                & (PlayerData.steam_id == PlayerPresence.steam_id),
            )
            .where(
                PlayerPresence.project_id == project,
                PlayerPresence.status == "afk",
                PlayerPresence.active_since <= now - AFK_PROFILE_DELAY_MS,
                func.nullif(
                    func.btrim(responses["browse-full"]["payload"]["steam_name"].astext), ""
                ).is_(None),
                func.nullif(
                    func.btrim(responses["details"]["payload"]["player"]["steam_name"].astext), ""
                ).is_(None),
                or_(
                    new_session,
                    and_(
                        attempt["payload"]["finished"].astext == "false",
                        attempts < AFK_PROFILE_ATTEMPTS,
                        attempted_at <= now - AFK_PROFILE_RETRY_MS,
                    ),
                ),
            )
            .order_by(PlayerPresence.active_since, PlayerPresence.steam_id)
            .limit(1)
            .with_for_update(of=PlayerPresence, skip_locked=True)
        )
    ).one_or_none()
    if result is None:
        return None
    steam_id, active_since, is_new, previous_attempts = result
    job = AfkProfileJob(steam_id, active_since, 1 if is_new else previous_attempts + 1)
    await save_response(
        db,
        project,
        job.steam_id,
        AFK_PROFILE_SOURCE,
        now,
        {"attempts": job.attempts, "finished": False},
    )
    return job


async def load_afk_profile(
    db: AsyncSession, client: RustAppClient, project: int, job: AfkProfileJob
) -> None:
    observed_at = now_ms()
    try:
        profile, data = await fetch_profile(
            client, project, job.steam_id, afk_since=job.active_since
        )
    except RustAppHTTPError as exc:
        if exc.status_code not in (400, 404, 422):
            raise
        logger.info("Модерация: профиль AFK пока недоступен | SteamID=%s", job.steam_id)
    else:
        presence = await db.get(PlayerPresence, (project, job.steam_id))
        if (
            presence is None
            or presence.active_since != job.active_since
            or presence.status not in PRESENT
        ):
            return
        await cache_profile(db, project, job.steam_id, data)
        await db.refresh(presence, with_for_update=True)
        if (
            presence.active_since == job.active_since
            and profile.server_id is not None
            and profile.status in PRESENT
        ):
            observe_server(db, presence, profile.server_id, profile.last_no_license, observed_at)
        logger.info("Модерация: догружен профиль игрока в AFK | SteamID=%s", job.steam_id)
        await save_response(
            db,
            project,
            job.steam_id,
            AFK_PROFILE_SOURCE,
            now_ms(),
            {"attempts": job.attempts, "finished": True},
        )
