from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.project import ProjectPlayerCount, ProjectSnapshot

SNAPSHOT_TIMEZONE = timezone(timedelta(hours=3), "MSK")
SNAPSHOT_HOUR = 23
GROWTH_HISTORY_DAYS = 30


async def save_project_snapshot(
    db: AsyncSession, project_id: int, source: str, fetched_at: datetime, payload: dict
) -> None:
    statement = insert(ProjectSnapshot).values(
        project_id=project_id, source=source, fetched_at=fetched_at, payload=payload
    )
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=[ProjectSnapshot.project_id, ProjectSnapshot.source],
            set_={
                "fetched_at": statement.excluded.fetched_at,
                "payload": statement.excluded.payload,
            },
            where=ProjectSnapshot.fetched_at < statement.excluded.fetched_at,
        )
    )


async def project_snapshots(db: AsyncSession, project_id: int) -> dict:
    rows = await db.execute(
        select(ProjectSnapshot.source, ProjectSnapshot.fetched_at, ProjectSnapshot.payload).where(
            ProjectSnapshot.project_id == project_id
        )
    )
    return {source: {**payload, "fetched_at": at.isoformat()} for source, at, payload in rows}


async def save_daily_player_count(
    db: AsyncSession, project_id: int, observed_at: datetime, players: int
) -> date | None:
    local_time = observed_at.astimezone(SNAPSHOT_TIMEZONE)
    if local_time.hour < SNAPSHOT_HOUR:
        return None
    # The first successful observation in the last hour of the day is final.
    statement = insert(ProjectPlayerCount).values(
        project_id=project_id, day=local_time.date(), observed_at=observed_at, players=players
    )
    await db.execute(statement.on_conflict_do_nothing())
    return local_time.date()


async def project_player_growth(db: AsyncSession, project_id: int, now: datetime) -> list[dict]:
    local_time = now.astimezone(SNAPSHOT_TIMEZONE)
    one_day = timedelta(days=1)
    end = local_time.date()
    if local_time.hour < SNAPSHOT_HOUR:
        end -= one_day
    start = end - timedelta(days=GROWTH_HISTORY_DAYS - 1)
    model = ProjectPlayerCount
    counts = {
        row.day: row
        for row in await db.scalars(
            select(model).where(
                model.project_id == project_id, model.day.between(start - one_day, end)
            )
        )
    }
    history = []
    for i in range(GROWTH_HISTORY_DAYS):
        day = start + timedelta(days=i)
        record, yesterday = counts.get(day), counts.get(day - one_day)
        delta = record.players - yesterday.players if record and yesterday else None
        history.append({
            "day": day.isoformat(),
            "players": record.players if record else None,
            "delta": delta if delta is not None and delta >= 0 else None,
            "observed_at": record.observed_at.isoformat() if record else None,
        })
    return history
