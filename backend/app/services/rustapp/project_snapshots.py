import asyncio
import logging
from datetime import UTC, datetime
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
from app.crud.projects import save_daily_player_count, save_project_snapshot
from app.schemas.rustapp.project import ProjectTariff

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 600


async def refresh_project_snapshots(
    sessions: async_sessionmaker[AsyncSession],
    project_id: int,
    core_client: RustAppClient,
    court_client: RustAppClient,
) -> float:
    for source, fetch in (
        ("tariff", partial(fetch_project_tariff, court_client)),
        ("profile", partial(fetch_project_profile, core_client, project_id)),
        ("court", partial(fetch_project_court, court_client, project_id)),
    ):
        fetched_at = datetime.now(UTC)
        try:
            data = await fetch()
            observed_at = datetime.now(UTC)
            async with sessions.begin() as db:
                await save_project_snapshot(db, project_id, source, fetched_at, data.model_dump())
                if isinstance(data, ProjectTariff) and (usage := data.tariff_project_usage):
                    await save_daily_player_count(db, project_id, observed_at, usage.players_db)
        except (RustAppError, ValueError, SQLAlchemyError, OSError) as exc:
            logger.warning(
                "Не удалось обновить сведения о проекте | %s | %s", source, type(exc).__name__
            )
            if isinstance(exc, RustAppHTTPError) and exc.status_code == 429:
                return max(REFRESH_SECONDS, parse_retry_after(exc.retry_after) or 0)
    return REFRESH_SECONDS


async def monitor_project_snapshots(
    sessions: async_sessionmaker[AsyncSession],
    project_id: int,
    core_client: RustAppClient,
    court_client: RustAppClient,
) -> None:
    while True:
        delay = await refresh_project_snapshots(sessions, project_id, core_client, court_client)
        await asyncio.sleep(delay)
