from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.moderation import RegistrationBatch
from app.services.moderation.registration_scan import lock_batches


class BatchChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: int | None = Field(default=None, gt=0, le=2**63 - 1)
    revision: int | None = Field(default=None, gt=0)
    start_s: int = Field(ge=1063324800, le=4102444800)
    end_s: int = Field(ge=1063324800, le=4102444800)
    mode: Literal["observe", "review", "ignored", "remove"]

    @model_validator(mode="after")
    def validate_change(self):
        if not 0 <= self.end_s - self.start_s < 259200:
            raise ValueError("Интервал должен быть не длиннее трёх суток")
        if (self.id is None) != (self.revision is None):
            raise ValueError("Укажите номер и версию интервала")
        if self.id is None and self.mode in ("ignored", "remove"):
            raise ValueError("Для удаления нужен номер интервала")
        return self


async def list_batches(db: AsyncSession, project: int) -> list[dict]:
    rows = await db.scalars(
        select(RegistrationBatch)
        .where(
            RegistrationBatch.project_id == project,
            RegistrationBatch.mode.in_(("observe", "review", "suggested")),
        )
        .order_by(RegistrationBatch.start_s.desc())
    )
    return [
        dict(
            id=b.id,
            revision=b.revision,
            start_s=b.start_s,
            end_s=b.end_s,
            mode=b.mode,
            stats=b.stats,
        )
        for b in rows
    ]


async def change_batch(db: AsyncSession, project: int, change: BatchChange) -> None:
    await lock_batches(db, project)
    if change.id is None:
        batch = RegistrationBatch(project_id=project)
    else:
        batch = await db.scalar(
            select(RegistrationBatch)
            .where(
                RegistrationBatch.id == change.id,
                RegistrationBatch.project_id == project,
                RegistrationBatch.revision == change.revision,
                RegistrationBatch.mode.in_(("observe", "review", "suggested")),
            )
            .with_for_update()
        )
        if not batch:
            raise ValueError("Интервал уже изменён. Обновите список.")
        if change.mode in ("remove", "ignored"):
            # Keep a tombstone so P20 cannot immediately suggest the same series again.
            batch.mode = "ignored"
            batch.revision += 1
            return
        if (change.start_s, change.end_s) != (batch.start_s, batch.end_s):
            batch.stats = None
        batch.revision += 1
    overlap = await db.scalar(
        select(RegistrationBatch.id).where(
            RegistrationBatch.project_id == project,
            RegistrationBatch.id != change.id,
            RegistrationBatch.mode.in_(("observe", "review", "suggested")),
            RegistrationBatch.start_s <= change.end_s,
            RegistrationBatch.end_s >= change.start_s,
        )
    )
    if overlap is not None:
        raise ValueError(f"Период пересекается с интервалом №{overlap}.")
    batch.start_s, batch.end_s, batch.mode = change.start_s, change.end_s, change.mode
    db.add(batch)
    await db.flush()
