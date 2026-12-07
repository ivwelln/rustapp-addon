import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx2
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.clients.rustapp.client import RustAppClient, create_rustapp_http_client
from app.core.config import Settings
from app.crud.projects import project_player_growth, save_daily_player_count
from app.services.rustapp import project_snapshots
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


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_listener_retries_only_the_daily_counter_after_tariff_error(monkeypatch):
    project = uuid4().int % (2**30) + 1
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    initial = datetime(2026, 12, 1, 19, 57, tzinfo=UTC)
    time = initial
    requests = []
    delays = []

    class StopMonitor(Exception):
        pass

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return time.astimezone(tz)

    async def sleep(delay):
        nonlocal time
        delays.append(delay)
        time += timedelta(seconds=delay)
        if len(delays) == 3:
            raise StopMonitor

    monkeypatch.setattr(project_snapshots, "datetime", Clock)
    monkeypatch.setattr(project_snapshots, "asyncio", SimpleNamespace(sleep=sleep))

    def respond(req):
        path = req.url.path
        requests.append(path)
        timestamp = int(time.timestamp() * 1000)
        if path == "/tariff/" and time.minute == 0:
            return httpx2.Response(503)
        results = {
            "/tariff/": {
                "tariff": {"tier": "plus", "players_limit": None, "servers_limit": 3},
                "tariff_project_usage": {
                    "players_db": 120, "servers_db": 1, "updated_at": timestamp,
                },
                "active_until": None, "is_trial": False,
            },
            "/project": [{"id": project, "name": "Тест"}],
            "/court": {"project_id": project, "created_at": timestamp, "servers": []},
        }
        return httpx2.Response(200, json=results[path])

    try:
        settings = Settings(rustapp_access_token="test", rustapp_project_id=project)
        async with create_rustapp_http_client(
            settings, transport=httpx2.MockTransport(respond)
        ) as http:
            with pytest.raises(StopMonitor):
                await project_snapshots.monitor_project_snapshots(
                    sessions, project, RustAppClient(http), RustAppClient(http)
                )
        assert delays == [180, 300, 600]
        assert requests == ["/tariff/", "/project", "/court"] * 2 + ["/tariff/"]
        async with sessions() as db:
            history = await project_player_growth(db, project, time)
        assert history[-1] == {
            "day": "2026-12-01", "players": 120, "delta": None,
            "observed_at": "2026-12-01T20:05:00+00:00",
        }
    finally:
        await engine.dispose()
