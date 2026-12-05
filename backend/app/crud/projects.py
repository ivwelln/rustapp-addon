from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.project import ProjectSnapshot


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
