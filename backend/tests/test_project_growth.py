import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.crud.projects import project_player_growth, save_daily_player_count
from app.services.rustapp.project_snapshots import next_refresh


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_daily_counts_use_moscow_time_and_only_adjacent_days_produce_deltas():
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    project = uuid4().int % (2**30) + 1
    first = datetime(2026, 12, 1, 20, 4, tzinfo=UTC)

    def days(n):
        return timedelta(days=n)

    try:
        async with sessions.begin() as db:
            await save_daily_player_count(db, project, first - timedelta(minutes=5), 800)
            await save_daily_player_count(db, project, first, 1000)
            await save_daily_player_count(db, project, first + timedelta(minutes=6), 1008)
            await save_daily_player_count(db, project, first + days(1), 1015)
            await save_daily_player_count(db, project, first + days(3), 1022)
            await save_daily_player_count(db, project, first + days(4), 1018)
            await save_daily_player_count(db, project + 1, first + days(2), 2000)
        async with sessions() as db:
            history = await project_player_growth(db, project, first + days(4))
            assert len(history) == 30
            assert [(item["day"], item["players"], item["delta"]) for item in history[-5:]] == [
                ("2026-12-01", 1000, None),
                ("2026-12-02", 1015, 15),
                ("2026-12-03", None, None),
                ("2026-12-04", 1022, None),
                ("2026-12-05", 1018, None),
            ]
            assert history[-5]["observed_at"] == first.isoformat()
            before_cutoff = first + days(4) - timedelta(minutes=5)
            before = await project_player_growth(db, project, before_cutoff)
            assert before[-1]["day"] == "2026-12-04"
    finally:
        await engine.dispose()


def test_refresh_aligns_to_cutoff_and_retries_without_ignoring_rate_limits():
    cutoff = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
    assert next_refresh(cutoff - timedelta(minutes=3), None, None) == 180
    assert next_refresh(cutoff, None, None) == 300
    assert next_refresh(cutoff + timedelta(minutes=5), None, 480) == 480
    assert next_refresh(cutoff + timedelta(minutes=10), cutoff.date(), None) == 600
