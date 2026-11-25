import json
import sqlite3
from contextlib import closing

import httpx2

from app.clients.rustapp.client import RustAppClient, create_rustapp_http_client
from app.core.config import Settings
from app.workers import collect_rustapp_pilot as pilot
from app.workers import collect_rustapp_research as research


async def test_combat_collection_uses_only_first_page_and_respects_cutoff(tmp_path, monkeypatch):
    monkeypatch.setattr(pilot, "MIN_INTERVAL", 0)
    steam_id = "76561198000000001"
    cutoff = 1_790_000_000_001
    requested = []

    def respond(request):
        assert request.url.path == f"/players/{steam_id}/kill-feed"
        query = request.url.params
        assert int(query["time_to"]) == cutoff - 1
        page = int(query["page"])
        requested.append(page)
        rows = [
            {
                "id": page * 25 + i,
                "created_at": cutoff - 1 - i if i != 1 else cutoff,
                "initiator": {"steam_id": steam_id if i != 2 else "another-player"},
                "hit_history": [{"bone": "head"}],
            }
            for i in range(25)
        ]
        return httpx2.Response(200, json={"page": page, "limit": 25, "results": rows})

    settings = Settings(rustapp_access_token="test-token", rustapp_project_id=42, _secrets_dir=())
    with (
        closing(sqlite3.connect(":memory:")) as db,
        closing(sqlite3.connect(":memory:")) as budget_db,
    ):
        archive = pilot.Archive(
            tmp_path, db, budget=pilot.RequestBudget(budget_db), project_id=42, reasons=("чит",)
        )
        async with create_rustapp_http_client(
            settings, transport=httpx2.MockTransport(respond)
        ) as http:
            client = pilot.Collector(RustAppClient(http), archive)
            case = {"steam_id": steam_id, "cutoff_ms": cutoff}
            result = await research.collect_source(client, case, "kill-feed")
            assert await research.collect_source(client, case, "kill-feed") == result

    assert requested == [0]
    assert result == {
        "state": "complete",
        "pages_used": 1,
        "reached_end": False,
        "feed_rows": 25,
        "in_window": 24,
        "kills": 23,
        "kills_with_hit_history": 23,
        "hit_entries_in_kills": 23,
    }


async def test_checks_reuse_archived_count_and_save_only_total(tmp_path, monkeypatch):
    monkeypatch.setattr(pilot, "MIN_INTERVAL", 0)
    old_path = "/players/76561198000000001/checks"
    new_path = "/players/76561198000000002/checks"
    calls = []

    def respond(request):
        calls.append((request.url.path, request.url.params["limit"]))
        return httpx2.Response(200, json={"total": 12, "results": [{"id": 123}]})

    settings = Settings(rustapp_access_token="test-token", rustapp_project_id=42, _secrets_dir=())
    with (
        closing(sqlite3.connect(":memory:")) as db,
        closing(sqlite3.connect(":memory:")) as budget_db,
    ):
        archive = pilot.Archive(
            tmp_path, db, budget=pilot.RequestBudget(budget_db), project_id=42, reasons=("чит",)
        )
        async with create_rustapp_http_client(
            settings, transport=httpx2.MockTransport(respond)
        ) as http:
            collector = pilot.Collector(RustAppClient(http), archive)
            await collector.get(old_path, limit=20, page=0)
            expected = {"state": "complete", "total_checks": 12}
            assert await research.get_check_count(collector, old_path) == expected
            assert await research.get_check_count(collector, new_path) == expected
            assert await research.get_check_count(collector, new_path) == expected
        key = db.execute("SELECT key FROM responses WHERE path = ?", (new_path,)).fetchone()[0]
        assert json.loads((archive.raw / f"{key}.json").read_bytes()) == {"total": 12}
    assert calls == [(old_path, "20"), (new_path, "1")]
