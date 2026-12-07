import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import partial

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.rustapp.client import RustAppClient
from app.clients.rustapp.exceptions import RustAppError, RustAppHTTPError
from app.clients.rustapp.project import (
    fetch_project_court,
    fetch_project_profile,
    fetch_project_tariff,
)
from app.clients.rustapp.retry_after import parse_retry_after
from app.crud.projects import (
    SNAPSHOT_HOUR,
    SNAPSHOT_TIMEZONE,
    save_daily_player_count,
    save_project_snapshot,
)
from app.schemas.rustapp.project import ProjectTariff

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 600
DAILY_RETRY_SECONDS = 300


@dataclass(frozen=True)
class RefreshResult:
    saved_day: date | None = None
    retry_after: float | None = None


def next_refresh(now: datetime, saved_day: date | None, retry_after: float | None) -> float:
    local = now.astimezone(SNAPSHOT_TIMEZONE)
    cutoff = local.replace(hour=SNAPSHOT_HOUR, minute=0, second=0, microsecond=0)
    if local < cutoff:
        delay = min(REFRESH_SECONDS, (cutoff - local).total_seconds())
    elif saved_day != local.date():
        delay = DAILY_RETRY_SECONDS
    else:
        delay = REFRESH_SECONDS
    return max(delay, retry_after or 0)


async def refresh_project_snapshots(
    sessions: async_sessionmaker[AsyncSession],
    project_id: int,
    core_client: RustAppClient,
    court_client: RustAppClient,
    *,
    tariff_only: bool = False,
) -> RefreshResult:
    sources = (
        ("tariff", partial(fetch_project_tariff, court_client)),
        ("profile", partial(fetch_project_profile, core_client, project_id)),
        ("court", partial(fetch_project_court, court_client, project_id)),
    )
    saved_day = None
    for source, fetch in sources[:1] if tariff_only else sources:
        fetched_at = datetime.now(UTC)
        try:
            data = await fetch()
            observed_at = datetime.now(UTC)
            recorded = None
            async with sessions.begin() as db:
                await save_project_snapshot(db, project_id, source, fetched_at, data.model_dump())
                if isinstance(data, ProjectTariff) and (usage := data.tariff_project_usage):
                    recorded = await save_daily_player_count(
                        db, project_id, observed_at, usage.players_db
                    )
            if recorded is not None:
                saved_day = recorded
        except (RustAppError, ValueError, SQLAlchemyError, OSError) as exc:
            logger.warning(
                "Не удалось обновить сведения о проекте | %s | %s", source, type(exc).__name__
            )
            if isinstance(exc, RustAppHTTPError) and exc.status_code == 429:
                return RefreshResult(saved_day, parse_retry_after(exc.retry_after) or 60)
    return RefreshResult(saved_day)


async def monitor_project_snapshots(
    sessions: async_sessionmaker[AsyncSession],
    project_id: int,
    core_client: RustAppClient,
    court_client: RustAppClient,
) -> None:
    saved_day = None
    retry_day = None
    while True:
        now = datetime.now(UTC).astimezone(SNAPSHOT_TIMEZONE)
        result = await refresh_project_snapshots(
            sessions, project_id, core_client, court_client,
            tariff_only=now.hour == SNAPSHOT_HOUR and retry_day == now.date(),
        )
        saved_day = result.saved_day or saved_day
        now = datetime.now(UTC)
        local = now.astimezone(SNAPSHOT_TIMEZONE)
        pending = local.hour == SNAPSHOT_HOUR and saved_day != local.date()
        retry_day = local.date() if pending else None
        await asyncio.sleep(next_refresh(now, saved_day, result.retry_after))
