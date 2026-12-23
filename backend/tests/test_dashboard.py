import os
import re
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx2
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.clients.rustapp.client import (
    RUSTAPP_CORE_URL,
    RustAppClient,
    create_rustapp_http_client,
)
from app.core.config import Settings
from app.crud.moderation import now_ms
from app.crud.player_data import save_response
from app.crud.presence import confirm_presence_connection, save_presence
from app.main import app
from app.models import (
    CollectionJob,
    CombatKill,
    Decision,
    Observation,
    Player,
    PlayerReport,
    TelegramSubscription,
)
from app.services.dashboard.roster import DAY_MS, online_players
from app.services.dashboard.updates import DashboardUpdates
from app.services.moderation.collect import cache_profile
from app.services.moderation.subscriptions import unsubscribe
from app.services.rustapp.project_snapshots import refresh_project_snapshots


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_dashboard_project_info_uses_scoped_sanitized_snapshots(monkeypatch):
    project = uuid4().int % (2**30) + 1
    settings = Settings(rustapp_project_id=project, rustapp_access_token="test")
    now = now_ms()
    tariff = {"tier": "plus", "players_limit": None, "servers_limit": 5}
    usage = {"players_db": 123, "servers_db": 2, "updated_at": now}
    replies = {
        ("core.rustapp.io", "/project"): [
            {"id": project + 1, "name": "Другой проект"},
            {"id": project, "name": "Свой проект", "permissions": ["write"], "owner_client_id": 6},
        ],
        ("court.rustapp.io", "/court"): {
            "project_id": project,
            "created_at": now,
            "servers": [{"deleted": False, "name": "Сервер"}, {"deleted": True}],
            "options": {"ban_limit_amount_per_interval": 20},
        },
        ("court.rustapp.io", "/tariff/"): {
            "tariff": {**tariff, "month_price": 999},
            "tariff_project_usage": usage,
            "active_until": now + DAY_MS,
            "is_trial": False,
            "renew_failed": True,
        },
    }

    def reply(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        assert request.headers["project-id"] == str(project)
        assert request.headers["authorization"] == "Bearer test"
        return httpx2.Response(200, json=replies[request.url.host, request.url.path])

    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    monkeypatch.setattr(app.state, "dashboard_sessions", sessions, raising=False)
    monkeypatch.setattr(app.state, "dashboard_project", project, raising=False)
    monkeypatch.setattr(app.state, "dashboard_server", 321, raising=False)
    monkeypatch.setattr(app.state, "dashboard_public", True, raising=False)
    monkeypatch.setattr(app.state, "dashboard_updates", DashboardUpdates(), raising=False)
    try:
        async with (
            create_rustapp_http_client(
                settings, base_url=RUSTAPP_CORE_URL, transport=httpx2.MockTransport(reply)
            ) as core,
            create_rustapp_http_client(settings, transport=httpx2.MockTransport(reply)) as court,
        ):
            await refresh_project_snapshots(
                sessions, project, RustAppClient(core), RustAppClient(court)
            )
            replies["court.rustapp.io", "/tariff/"] = {"error": "unavailable"}
            replies["court.rustapp.io", "/court"] = {
                "project_id": project + 1,
                "created_at": now,
                "servers": [],
            }
            await refresh_project_snapshots(
                sessions, project, RustAppClient(core), RustAppClient(court)
            )

        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="https://panel.example.com"
        ) as client:
            assert (await client.get("/ready")).status_code == 200
            response = await client.get("/api/dashboard")
        assert response.status_code == 200
        assert response.json()["moderation_server_id"] == 321
        details = response.json()["project_details"]
        assert set(details) == {"profile", "court", "tariff"}
        for item in details.values():
            assert item.pop("fetched_at")
        assert details == {
            "profile": {"name": "Свой проект"},
            "court": {"created_at": now, "servers": 1},
            "tariff": {
                "tariff": tariff,
                "tariff_project_usage": usage,
                "active_until": now + DAY_MS,
                "is_trial": False,
            },
        }
    finally:
        await engine.dispose()


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_public_dashboard_shows_telegram_profiles_without_private_fields(
    monkeypatch, authorize
):
    project = uuid4().int % (2**30) + 1
    chat_id = uuid4().int % (2**40) + 1
    steam_id = "76561198000004562"
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    monkeypatch.setattr(app.state, "dashboard_sessions", sessions, raising=False)
    monkeypatch.setattr(app.state, "dashboard_project", project, raising=False)
    monkeypatch.setitem(app.state._state, "dashboard_public", True)
    monkeypatch.setattr(app.state, "dashboard_updates", DashboardUpdates(), raising=False)
    try:
        async with sessions.begin() as db:
            subscriber = TelegramSubscription(
                chat_id=chat_id, display_name="Подписчик", username="rust_subscriber"
            )
            unnamed = TelegramSubscription(chat_id=chat_id + 1)
            decision = Decision(
                project_id=project,
                steam_id=steam_id,
                server_id=163,
                connected_at=1,
                primary_pattern="P11",
                state="recorded",
                action="observe",
                verdict_note="Служебная заметка",
                matches={
                    "P11": {
                        "at": 7,
                        "settings": {"report_minutes": 5},
                        "evidence": {
                            "kills": [],
                            "reports": [{"id": 1, "author": "76561198000004563"}],
                        },
                    }
                },
            )
            await authorize(db, project, chat_id)
            await authorize(db, project, chat_id + 1)
            db.add_all((subscriber, unnamed, decision))
            await db.flush()
            number, decision_id = str(subscriber.dashboard_id), decision.id
            unnamed_number = str(unnamed.dashboard_id)
        transport = httpx2.ASGITransport(app=app)
        origin = "https://panel.example.com"
        async with httpx2.AsyncClient(transport=transport, base_url=origin) as client:
            assert (await client.get("/")).status_code == 200
            data = (await client.get("/api/dashboard")).json()
            assert data["can_review_decisions"] is False
            by_number = {item["number"]: item for item in data["telegram_subscribers"]}
            assert by_number[number] == {
                "number": number, "name": "Подписчик", "username": "rust_subscriber",
            }
            assert by_number[unnamed_number] == {
                "number": unnamed_number, "name": None, "username": None,
            }
            assert all(
                set(value) == {"number", "name", "username"} for value in by_number.values()
            )
            card = (await client.get(f"/api/dashboard/decisions/{decision_id}")).json()
            assert card["verdict_note"] is None
            assert "author" not in card["rules"][0]["evidence"]["reports"][0]
            response = await client.put(
                f"/api/dashboard/decisions/{decision_id}",
                json={"verdict": "false_positive"}, headers={"Origin": origin},
            )
            assert response.status_code == 405
        app.state.dashboard_public = False
        async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            data = (await client.get("/api/dashboard")).json()
            assert data["can_review_decisions"] is True
            by_number = {item["number"]: item for item in data["telegram_subscribers"]}
            assert by_number[number]["name"] == "Подписчик"
            assert by_number[number]["since"]
            assert "chat_id" not in by_number[number]
    finally:
        async with sessions.begin() as db:
            await unsubscribe(db, chat_id)
            await unsubscribe(db, chat_id + 1)
        await engine.dispose()


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_public_dashboard_edits_settings_from_same_origin(monkeypatch):
    project = uuid4().int % (2**30) + 1
    origin = "https://panel.example.com"
    headers = {"Origin": origin}
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    monkeypatch.setattr(app.state, "dashboard_sessions", sessions, raising=False)
    monkeypatch.setattr(app.state, "dashboard_project", project, raising=False)
    monkeypatch.setattr(app.state, "dashboard_public", True, raising=False)
    monkeypatch.setattr(app.state, "dashboard_updates", DashboardUpdates(), raising=False)
    try:
        # Caddy terminates HTTPS. The internal request may reach Uvicorn over HTTP.
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://panel.example.com"
        ) as client:
            root = "/api/dashboard"
            assert (await client.get(f"{root}/admin")).status_code == 404
            before = (await client.get(root)).json()
            assert (before["autoban_enabled"], before["poll_seconds"], before["trusted"]) == (
                True, 150, 0
            )
            assert before["p01_tolerance_seconds"] == 60
            batches = f"{root}/registration-batches"
            batch = {"start_s": 1700000000, "end_s": 1700000003, "mode": "observe"}
            assert (await client.put(batches, json=batch)).status_code == 403

            async def change(**patch):
                return await client.put(batches, headers=headers, json={**batch, **patch})

            assert (await change(mode="ban")).status_code == 422
            assert (await change(end_s=1699999999)).status_code == 422
            result = (await change()).json()["registration_batches"]
            assert len(result) == 1 and result[0]["mode"] == "observe"
            assert (await change()).status_code == 409
            key = result[0]["id"]
            assert (await change(id=key, revision=1, mode="review")).status_code == 200
            assert (await change(id=key, revision=1, mode="remove")).status_code == 409
            result = (await client.get(root)).json()["registration_batches"]
            assert result[0]["mode"] == "review"
            result = await change(id=key, revision=2, mode="remove")
            assert result.json()["registration_batches"] == []
            edits = (
                ("autoban", {"enabled": False}, "autoban_enabled", False),
                ("poll-interval", {"seconds": 45}, "poll_seconds", 45),
                ("p01-tolerance", {"seconds": 259200}, "p01_tolerance_seconds", 259200),
                ("players/76561198000004562/whitelist", {"enabled": True}, "trusted", 1),
            )
            for path, body, field, value in edits:
                url = f"{root}/{path}"
                assert (await client.put(url, json=body)).status_code == 403
                wrong_origin = await client.put(
                    url, json=body, headers={**headers, "Origin": "https://other.example.com"}
                )
                assert wrong_origin.status_code == 403
                generation = app.state.dashboard_updates.changed
                assert (await client.put(url, json=body, headers=headers)).status_code == 200
                assert generation.is_set()
                assert (await client.get(root)).json()[field] == value
            verdict = await client.put(
                f"{root}/decisions/1", json={"verdict": "false_positive"}, headers=headers
            )
            assert verdict.status_code == 405
            snapshot = (await client.get(root)).json()
            assert snapshot["autoban_enabled"] is False
            assert snapshot["poll_seconds"] == 45
            url = f"{root}/p01-tolerance"
            for invalid in (-1, 259201, True, 1.5, "60", None):
                result = await client.put(url, json={"seconds": invalid}, headers=headers)
                assert result.status_code == 422
            assert (await client.get(root)).json()["p01_tolerance_seconds"] == 259200
            assert (await client.put(url, json={"seconds": 0}, headers=headers)).status_code == 200
            assert (await client.get(root)).json()["p01_tolerance_seconds"] == 0
            assert snapshot["can_review_decisions"] is False
    finally:
        await engine.dispose()


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_dashboard_manual_whitelist_and_live_interval(monkeypatch):
    project = uuid4().int % (2**30) + 1
    now = now_ms()
    normal, reported, licensed, manual = [str(76561198000000010 + index) for index in range(4)]
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    monkeypatch.setattr(app.state, "dashboard_sessions", sessions, raising=False)
    monkeypatch.setattr(app.state, "dashboard_project", project, raising=False)
    try:
        async with sessions.begin() as db:
            await save_presence(
                db,
                project,
                dict.fromkeys((normal, reported, licensed, manual), "online"),
                now * 1_000_000,
            )
            db.add(
                Player(
                    project_id=project,
                    steam_id=licensed,
                    is_whitelisted=True,
                    whitelist_reason="license",
                )
            )
            for steam_id, report_pending in ((normal, False), (reported, True)):
                db.add(
                    CollectionJob(
                        project_id=project,
                        steam_id=steam_id,
                        requested_at=now,
                        collected_at=now,
                        due_at=now + 150_000,
                        report_pending=report_pending,
                    )
                )
        async with httpx2.AsyncClient(
            base_url="http://127.0.0.1", transport=httpx2.ASGITransport(app=app)
        ) as client:
            snapshot_path = "/api/dashboard"
            interval_path = f"{snapshot_path}/poll-interval"
            whitelist_path = f"{snapshot_path}/players/{manual}/whitelist"
            assert (await client.get(snapshot_path)).json()["poll_seconds"] == 150
            for seconds in (9, 181):
                response = await client.put(interval_path, json={"seconds": seconds})
                assert response.status_code == 422
            for seconds in (10, 30, 180):
                response = await client.put(interval_path, json={"seconds": seconds})
                assert response.json() == {"seconds": seconds}
            changed = await client.put(interval_path, json={"seconds": 45})
            assert changed.json() == {"seconds": 45}
            assert (await client.get(snapshot_path)).json()["poll_seconds"] == 45
            added = await client.put(whitelist_path, json={"enabled": True})
            assert added.json() == {"trusted": True, "whitelist_reason": "manual"}
            roster = (await client.get(snapshot_path)).json()["players"]
            assert next(player for player in roster if player["steam_id"] == manual)["trusted"]
            automatic = await client.put(
                f"{snapshot_path}/players/{licensed}/whitelist", json={"enabled": False}
            )
            assert automatic.json() == {"trusted": True, "whitelist_reason": "license"}
            removed = await client.put(whitelist_path, json={"enabled": False})
            assert removed.json() == {"trusted": False, "whitelist_reason": None}
        async with sessions() as db:
            assert (await db.get(CollectionJob, (project, normal))).due_at == now + 45_000
            assert (await db.get(CollectionJob, (project, reported))).due_at == now + 150_000
            assert (await db.get(CollectionJob, (project, manual))).due_at <= now_ms()
    finally:
        await engine.dispose()


async def test_dashboard_is_local_and_assets_are_served():
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(base_url="http://127.0.0.1", transport=transport) as client:
        page = await client.get("/")
        assert page.status_code == 200 and "Обзор проекта" in page.text
        assert page.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert "https://avatars.akamai.steamstatic.com" in page.headers["content-security-policy"]
        assert "Правила модерации" in page.text and "P09" in page.text
        assert 'id="refresh"' not in page.text
        assert (await client.get("/dashboard-assets/rustapp.ico")).content.startswith(
            b"\x00\x00\x01\x00"
        )
        assert 'type="module" src="/dashboard-assets/dashboard.js"' in page.text
        assert '/dashboard-assets/glass.css' in page.text
        bundle = await client.get("/dashboard-assets/dashboard.js")
        assert bundle.status_code == 200
        chunks = set(re.findall(r"chunk-[a-zA-Z0-9_-]+\.js", bundle.text))
        assert "chunk-react.js" in chunks
        for name in chunks:
            assert (await client.get(f"/dashboard-assets/{name}")).status_code == 200
        assert (await client.get("/dashboard-assets/glass.css")).status_code == 200
        assert (await client.get("/dashboard-assets/chunk-missing.js")).status_code == 404
        assert (await client.get("/dashboard-assets/main.tsx")).status_code == 404
        assert (await client.get("/dashboard-assets/charts.js")).status_code == 200
        assert (await client.get("/dashboard-assets/dashboard.css")).status_code == 200
        external = await client.get("/api/dashboard", headers={"Host": "other.example"})
        assert external.status_code == 403


@pytest.mark.parametrize("public", [False, True])
async def test_dashboard_pages_have_direct_links_and_one_active_section(monkeypatch, public):
    monkeypatch.setattr(app.state, "dashboard_public", public, raising=False)
    pages = {
        "/": ("overview", "Обзор проекта"),
        "/players": ("players", "Игроки"),
        "/decisions": ("decisions", "Решения модерации"),
        "/rules": ("rules", "Правила модерации"),
        "/telegram": ("telegram", "Telegram · доступ и диалоги"),
    }
    base_url = "https://panel.example.com" if public else "http://127.0.0.1"
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(base_url=base_url, transport=transport) as client:
        for path, (active, title) in pages.items():
            response = await client.get(path)
            assert response.status_code == 200
            html = response.text
            assert f"<title>{title} · RustApp</title>" in html
            assert f'data-current-page="{active}"' in html
            assert f'data-nav="{active}" aria-current="page"' in html
            assert html.count('aria-current="page"') == 1
            for href, (page, _) in pages.items():
                link = f'href="{href}" class="nav-link" data-nav="{page}"'
                assert link in html
                expected = "" if page == active else "hidden"
                assert f'data-page="{page}" aria-labelledby="{page}-title" {expected}>' in html
        assert (await client.get("/not-a-dashboard-page")).status_code == 404
        if public:
            assert (await client.put("/players")).status_code == 405


async def test_dashboard_reports_unavailable_when_database_connection_fails(monkeypatch):
    @asynccontextmanager
    async def disconnected():
        raise OSError("test database connection failure")
        yield

    monkeypatch.setattr(app.state, "dashboard_sessions", disconnected, raising=False)
    monkeypatch.setattr(app.state, "dashboard_project", 1, raising=False)
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(base_url="http://127.0.0.1", transport=transport) as client:
        assert (await client.get("/ready")).status_code == 503
        assert (await client.get("/api/dashboard")).status_code == 503


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_roster_only_shows_present_players_with_nontrusted_first():
    project = uuid4().int % (2**30) + 1
    now = now_ms()
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    steam_ids = ["76561198000001230", "76561198000001231", "76561198000001232"]
    active, trusted, offline = steam_ids
    avatar_url = f"https://avatars.akamai.steamstatic.com/{'a' * 40}_medium.jpg"
    try:
        async with sessions.begin() as db:
            await save_presence(
                db, project, {active: "online", trusted: "afk", offline: "online"}, now * 1_000_000
            )
            await save_presence(db, project, {offline: "offline"}, (now + 1) * 1_000_000)
            db.add(Player(project_id=project, steam_id=trusted, is_whitelisted=True))
            await save_response(
                db,
                project,
                active,
                "browse-full",
                now - 20,
                {
                    "steam_name": "Unnamed",
                    "steam_avatar": "https://untrusted.example/image.jpg",
                },
            )
            await save_response(
                db,
                project,
                active,
                "details",
                now,
                {
                    "player": {
                        "steam_name": "Zeta",
                        "steam_data": {"avatar_medium_url": avatar_url},
                        "ip": "192.0.2.4",
                        "ip_details": {
                            "provider": "Network",
                            "country_code": "RU",
                            "country_name": "Russia",
                        },
                    },
                },
            )
            await save_response(db, project, trusted, "browse-full", now, {"steam_name": "Alpha"})
            await save_response(db, project, active, "reports", now, {"total": 25, "results": []})
            db.add(
                PlayerReport(
                    project_id=project, steam_id=trusted, report_id=1, created_at=now, payload={}
                )
            )
            db.add_all(
                [
                    CombatKill(
                        project_id=project,
                        steam_id=active,
                        event_id=1,
                        server_id=163,
                        at=now - 10,
                        facts={},
                    ),
                    CombatKill(
                        project_id=project,
                        steam_id=active,
                        event_id=2,
                        server_id=163,
                        at=now - DAY_MS - 10,
                        facts={},
                    ),
                ]
            )
        async with sessions() as db:
            roster = await online_players(db, project, now)
        assert [player["steam_id"] for player in roster] == [active, trusted]
        assert [player["status"] for player in roster] == ["online", "afk"]
        assert [player["kills"] for player in roster] == [1, None]
        assert [player["reports"] for player in roster] == [25, 1]
        assert [player["avatar_url"] for player in roster] == [avatar_url, None]
        assert roster[0]["name"] == "Zeta" and roster[0]["provider"] == "Network"
        assert roster[0]["country_code"] == "RU" and "ip" not in roster[0]
    finally:
        await engine.dispose()


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_roster_prioritizes_only_eligible_pirates_with_observed_kd():
    project = uuid4().int % (2**30) + 1
    now = now_ms()
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    fixtures = [
        ("Alpha", 6, 2, True, False),
        ("Bravo", 5, 0, True, False),
        ("Charlie", 6, 0, False, False),
        ("Delta", 6, 0, None, False),
        ("Echo", 6, None, True, False),
        ("Tango", 6, 0, True, True),
        ("Yankee", 6, 0, None, False),
        ("Zulu", 6, 1, True, False),
    ]

    def event(event_id, victim, at, source_project=project):
        return {
            "id": event_id,
            "project_id": source_project,
            "created_at": at,
            "target": {"steam_id": victim},
        }

    try:
        async with sessions.begin() as db:
            for index, (name, kills, deaths, pirate, trusted) in enumerate(fixtures):
                steam_id = str(76561198000001240 + index)
                await save_presence(
                    db,
                    project,
                    {steam_id: "afk" if name == "Zulu" else "online"},
                    (now - 10_000) * 1_000_000,
                    server_info={steam_id: (163, pirate)},
                )
                db.add(
                    Player(
                        project_id=project,
                        steam_id=steam_id,
                        is_whitelisted=trusted,
                        last_client_kind="pirated" if name in {"Charlie", "Yankee"} else "unknown",
                    )
                )
                await save_response(db, project, steam_id, "browse-full", now, {"steam_name": name})
                if deaths is not None:
                    await save_response(
                        db, project, steam_id, "kill-feed", now - 2_000, {"results": []}
                    )
                db.add_all(
                    CombatKill(
                        project_id=project,
                        steam_id=steam_id,
                        event_id=100 * index + kill,
                        server_id=163,
                        at=now - 4_000,
                        facts={},
                    )
                    for kill in range(kills)
                )
                death_events = [
                    event(1_000 + 100 * index + death, steam_id, now - 4_000)
                    for death in range(deaths or 0)
                ]
                if name == "Zulu":
                    db.add(
                        CollectionJob(
                            project_id=project,
                            steam_id=steam_id,
                            requested_at=now - 8_000,
                            collected_at=now - 3_000,
                        )
                    )
                    death_events += [
                        death_events[0],
                        event(2000, steam_id, now - DAY_MS - 1),
                        event(2001, steam_id, now - 4_000, project + 1),
                        {**event(2002, steam_id, now), "created_at": "invalid"},
                    ]
                for _ in range(2):
                    db.add(
                        Observation(
                            project_id=project,
                            steam_id=steam_id,
                            source="kill-feed",
                            observed_at=now - 2_000,
                            payload={"results": death_events},
                        )
                    )
        async with sessions() as db:
            roster = await online_players(db, project, now)
        assert [player["name"] for player in roster] == [
            "Yankee",
            "Zulu",
            "Alpha",
            "Bravo",
            "Charlie",
            "Delta",
            "Echo",
            "Tango",
        ]
        assert [player["name"] for player in roster if player["priority"]] == ["Yankee", "Zulu"]
        assert roster[0]["deaths"] == 0
        zulu = roster[1]
        assert (zulu["kills"], zulu["deaths"], zulu["checked_at"]) == (6, 1, now - 2_000)
        assert next(player for player in roster if player["name"] == "Echo")["deaths"] is None
    finally:
        await engine.dispose()


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_decision_card_persists_local_verdict_and_shows_verified_reference(monkeypatch):
    project = uuid4().int % (2**30) + 1
    now = now_ms()
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    monkeypatch.setattr(app.state, "dashboard_sessions", sessions, raising=False)
    monkeypatch.setattr(app.state, "dashboard_project", project, raising=False)
    steam_id = "76561198000001231"
    try:
        async with sessions.begin() as db:
            decision = Decision(
                project_id=project,
                steam_id=steam_id,
                state="confirmed",
                action="ban",
                server_id=163,
                connected_at=now,
                joined_at=now,
                primary_pattern="P02",
                reference_ban_id=22,
                external_id=33,
                ban_ip="192.0.2.4",
                matches={
                    "P02": {
                        "at": now,
                        "settings": {"minutes": 60, "version": 1},
                        "evidence": {
                            "signed_at": now,
                            "bans": [
                                {"id": 11, "signed_at": now},
                                {"id": 22, "signed_at": now},
                            ],
                        },
                    }
                },
            )
            db.add(decision)
            db.add(Player(project_id=project, steam_id=steam_id))
            db.add(
                CombatKill(
                    project_id=project,
                    steam_id=steam_id,
                    event_id=1,
                    server_id=163,
                    at=now,
                    facts={},
                )
            )
            db.add(
                CombatKill(
                    project_id=project + 1,
                    steam_id=steam_id,
                    event_id=1,
                    server_id=163,
                    at=now,
                    facts={},
                )
            )
            await db.flush()
            path = f"/api/dashboard/decisions/{decision.id}"
            db.add_all(
                [
                    Decision(
                        project_id=project,
                        steam_id=steam_id,
                        state="recorded",
                        action="ban",
                        server_id=163,
                        connected_at=now + index + 1,
                        primary_pattern="P05",
                        matches={},
                    )
                    for index in range(40)
                ]
            )
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(base_url="http://127.0.0.1", transport=transport) as client:
            assert (await client.get("/ready")).json() == {"status": "ready"}
            initial = await client.get(path)
            assert initial.status_code == 200
            snapshot = await client.get("/api/dashboard")
            assert snapshot.json()["storage"] == {"players": 1, "kills": 1}
            assert snapshot.json()["autoban_enabled"] is True
            assert snapshot.json()["unreviewed_bans"] == 1
            assert snapshot.json()["decisions"][0]["ban_id"] == 33
            switch_path = "/api/dashboard/autoban"
            denied_switch = await client.put(
                switch_path, json={"enabled": False}, headers={"Origin": "https://other.example"}
            )
            assert denied_switch.status_code == 403
            assert (await client.put(switch_path, json={"enabled": "false"})).status_code == 422
            disabled = await client.put(
                switch_path, json={"enabled": False}, headers={"Origin": "http://127.0.0.1"}
            )
            assert disabled.json() == {"enabled": False}
            assert (await client.get("/api/dashboard")).json()["autoban_enabled"] is False
            assert (await client.put(switch_path, json={"enabled": True})).json() == {
                "enabled": True
            }
            assert initial.json()["joined_at"] == now
            assert initial.json()["reference_ban_id"] == 22 and "№22" in initial.json()["reason"]
            assert "192.0.2.4" not in initial.text
            data = {"verdict": "false_positive", "note": "Ручная проверка"}
            denied = await client.put(path, json=data, headers={"Origin": "https://other.example"})
            assert denied.status_code == 403
            saved = await client.put(path, json=data, headers={"Origin": "http://127.0.0.1"})
            assert saved.status_code == 200
            assert saved.json()["verdict_at"] >= now
            assert (await client.get(path)).json() == saved.json()
            assert saved.json()["state"] == "confirmed" and saved.json()["ban_id"] == 33
            assert (await client.get("/api/dashboard")).json()["unreviewed_bans"] == 0
            app.state.dashboard_project = project + 1
            assert (await client.get(path)).status_code == 404
    finally:
        await engine.dispose()


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_roster_uses_confirmed_seconds_only_for_current_connection():
    project = uuid4().int % (2**30) + 1
    sid = "76561198000001234"
    now = now_ms()
    start = now - 3_700_000
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    details = {
        "player": {"status": "online", "server_id": 163, "last_no_license": True},
        "entity": {"server_id": 163, "connected_at": start, "seconds_connected": 3661},
    }
    try:
        async with async_sessionmaker(engine).begin() as db:
            await confirm_presence_connection(db, project, now)
            await save_presence(
                db, project, {sid: "online"}, start * 1_000_000, server_info={sid: (163, True)}
            )
            await cache_profile(db, project, sid, details)
            (player,) = await online_players(db, project, now_ms())
            assert player["seconds_connected"] == 3661
            assert player["session_checked_at"] >= now
            assert player["checked_at"] is None
            await cache_profile(db, project, sid, {"player": details["player"]})
            (player,) = await online_players(db, project, now_ms())
            assert player["seconds_connected"] == 3661
            later = now_ms() + 1_000
            await save_presence(db, project, {sid: "offline"}, (later - 1) * 1_000_000)
            await save_presence(
                db, project, {sid: "online"}, later * 1_000_000, server_info={sid: (163, True)}
            )
            (player,) = await online_players(db, project, later)
            assert player["seconds_connected"] is None
            assert player["session_checked_at"] is None
    finally:
        await engine.dispose()
