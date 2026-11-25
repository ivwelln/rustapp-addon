import sqlite3
from contextlib import closing
from fcntl import LOCK_EX, LOCK_NB, flock
from types import SimpleNamespace

import httpx2
import pytest

from app.clients.rustapp.client import RustAppClient, create_rustapp_http_client
from app.core.config import Settings
from app.workers import collect_rustapp_pilot as pilot


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def time(self):
        return self.now

    def time_ns(self):
        return int(self.now * 1_000_000_000)

    async def sleep(self, delay):
        self.now += delay


def settings() -> Settings:
    return Settings(rustapp_access_token="test-token", rustapp_project_id=42, _secrets_dir=())


def archive_at(path, db, budget):
    path.mkdir()
    return pilot.Archive(
        path, db, budget=budget, project_id=42, reasons=("чит",), request_limit=pilot.REQUEST_LIMIT
    )


async def test_spacing_and_daily_budget_survive_reopening(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(pilot, "time", clock)
    monkeypatch.setattr(pilot, "asyncio", SimpleNamespace(sleep=clock.sleep))
    monkeypatch.setattr(pilot, "DAILY_REQUEST_LIMIT", 2)
    start = clock.now
    budget_path = tmp_path / "request-budget.sqlite3"
    with closing(sqlite3.connect(budget_path)) as db:
        await pilot.RequestBudget(db).reserve()

    with closing(sqlite3.connect(budget_path)) as db:
        budget = pilot.RequestBudget(db)
        await budget.reserve()
        assert clock.now == start + pilot.MIN_INTERVAL
        with pytest.raises(pilot.CollectionStopped, match="Общий лимит 2"):
            await budget.reserve()

        clock.now = start + pilot.DAY_SECONDS
        await budget.reserve()
        assert db.execute("SELECT COUNT(*) FROM request_attempts").fetchone()[0] == 2


async def test_daily_limit_override_preserves_spacing_and_shared_pause(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(pilot, "time", clock)
    monkeypatch.setattr(pilot, "asyncio", SimpleNamespace(sleep=clock.sleep))
    monkeypatch.setattr(pilot, "DAILY_REQUEST_LIMIT", 1)
    start = clock.now
    with closing(sqlite3.connect(":memory:")) as db:
        await pilot.RequestBudget(db).reserve()
        budget = pilot.RequestBudget(db, enforce_daily_limit=False)
        await budget.reserve()
        assert clock.now == start + pilot.MIN_INTERVAL
        assert db.execute("SELECT COUNT(*) FROM request_attempts").fetchone()[0] == 2
        budget.pause(60)
        with pytest.raises(pilot.CollectionStopped, match="Общая пауза"):
            await budget.reserve()


@pytest.mark.parametrize(
    ("status", "headers", "pause_seconds"),
    [
        (429, {"Retry-After": "7200"}, 7200),
        (429, {}, pilot.RATE_LIMIT_PAUSE),
        (403, {}, pilot.RATE_LIMIT_PAUSE),
        (503, {"Retry-After": "90"}, 90),
    ],
)
async def test_limit_stops_immediately_and_pauses_other_runs(
    tmp_path, monkeypatch, status, headers, pause_seconds
):
    clock = Clock()
    monkeypatch.setattr(pilot, "time", clock)
    monkeypatch.setattr(pilot, "asyncio", SimpleNamespace(sleep=clock.sleep))
    sent = []
    start = clock.now
    budget_path = tmp_path / "request-budget.sqlite3"

    def respond(request):
        sent.append(request.url.path)
        if request.url.path == "/ban/browse":
            return httpx2.Response(200, json={"results": []})
        return httpx2.Response(status, headers=headers)

    transport = httpx2.MockTransport(respond)
    async with create_rustapp_http_client(settings(), transport=transport) as http:
        client = RustAppClient(http)
        with (
            closing(sqlite3.connect(budget_path)) as budget_db,
            closing(sqlite3.connect(":memory:")) as db,
        ):
            budget = pilot.RequestBudget(budget_db)
            archive = archive_at(tmp_path / "first", db, budget)
            collector = pilot.Collector(client, archive)
            await collector.get("/ban/browse")
            with pytest.raises(pilot.CollectionStopped, match=f"HTTP {status}"):
                await collector.get("/check/browse")
            assert archive.attempts == len(sent) == 2
            assert await collector.get("/ban/browse") == {"results": []}

        with (
            closing(sqlite3.connect(budget_path)) as budget_db,
            closing(sqlite3.connect(":memory:")) as db,
        ):
            budget = pilot.RequestBudget(budget_db)
            assert budget_db.execute("SELECT paused_until FROM throttle").fetchone()[0] == (
                start + pilot.MIN_INTERVAL + pause_seconds
            )
            archive = archive_at(tmp_path / "second", db, budget)
            with pytest.raises(pilot.CollectionStopped, match="Общая пауза RustApp"):
                await pilot.Collector(client, archive).get("/ban/browse")
            assert archive.attempts == 0
            assert sent == ["/ban/browse", "/check/browse"]


async def test_two_collection_names_cannot_run_in_parallel(tmp_path, monkeypatch):
    monkeypatch.setattr(pilot, "ROOT", tmp_path)
    research_dir = tmp_path / ".rustapp-research"
    research_dir.mkdir()
    with (research_dir / "collect.lock").open("a") as first_collection:
        flock(first_collection, LOCK_EX | LOCK_NB)
        with pytest.raises(pilot.CollectionStopped, match="Другая выгрузка"):
            await pilot.run(
                settings(),
                "second",
                ("чит",),
                bans_only=True,
                use_mirror=False,
                macos_network=False,
            )
    assert not (research_dir / "request-budget.sqlite3").exists()


async def test_per_collection_limit_does_not_consume_shared_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(pilot, "REQUEST_LIMIT", 1)
    with (
        closing(sqlite3.connect(":memory:")) as budget_db,
        closing(sqlite3.connect(":memory:")) as db,
    ):
        archive = archive_at(tmp_path / "run", db, pilot.RequestBudget(budget_db))
        await archive.reserve_request()
        with pytest.raises(pilot.CollectionStopped, match="предел в 1"):
            await archive.reserve_request()
        assert budget_db.execute("SELECT COUNT(*) FROM request_attempts").fetchone()[0] == 1
