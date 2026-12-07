from datetime import date, datetime

from sqlalchemy import BigInteger, CheckConstraint, Date, DateTime, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ProjectSnapshot(Base):
    __tablename__ = "rustapp_project_snapshots"

    project_id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(Text, primary_key=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict] = mapped_column(JSONB)


class ProjectPlayerCount(Base):
    __tablename__ = "rustapp_project_player_counts"
    __table_args__ = (
        CheckConstraint("players >= 0", name="ck_rustapp_project_player_count_nonnegative"),
    )

    project_id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    players: Mapped[int] = mapped_column(BigInteger)
