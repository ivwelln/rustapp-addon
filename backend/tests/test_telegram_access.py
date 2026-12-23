import asyncio
import os
from uuid import uuid4

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.crud.telegram_access import PERMISSIONS, access, activate, issue, revoke
from app.main import app
from app.models.moderation import TelegramGrant
from app.services.dashboard.updates import DashboardUpdates

DISCORD = "123456789012345678"


@pytest.fixture
async def store():
    if not os.getenv("MODERATION_TEST_DB_URL"):
        pytest.skip("Требуется тестовая PostgreSQL")
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    project = uuid4().int % (2**29) + 1
    try:
        yield async_sessionmaker(engine, expire_on_commit=False), project
    finally:
        await engine.dispose()


async def test_only_owner_can_manage_invitations(store, monkeypatch):
    sessions, project = store
    for k, v in dict(
        dashboard_public=True,
        dashboard_project=project,
        dashboard_sessions=sessions,
        dashboard_updates=DashboardUpdates(),
        telegram_admin_token=None,
    ).items():
        monkeypatch.setitem(app.state._state, k, v)
    url = "/api/dashboard/telegram-access"
    origin = "https://panel.example.com"
    headers = {"Origin": origin, "X-RustApp-Admin": uuid4().hex}
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=origin
    ) as client:

        async def change(action="list", **kw):
            return await client.put(url, headers=headers, json=dict(action=action, **kw))

        assert (await change()).status_code == 403
        monkeypatch.setattr(
            app.state, "telegram_admin_token", SecretStr(headers["X-RustApp-Admin"])
        )
        assert (
            await client.put(url, headers={"Origin": origin}, json={"action": "list"})
        ).status_code == 403
        assert (
            await client.put(
                url,
                headers={**headers, "Origin": "https://elsewhere.test"},
                json={"action": "list"},
            )
        ).status_code == 403
        for discord, permissions in [
            ("not-an-id", ["stats"]),
            (DISCORD, []),
            (DISCORD, ["ban"]),
            (DISCORD, ["root"]),
            (DISCORD, ["screenshots"]),
        ]:
            assert (
                await change("issue", discord_id=discord, permissions=permissions)
            ).status_code == 422
        result = await change("issue", discord_id=DISCORD, permissions=list(PERMISSIONS))
        assert result.headers["cache-control"] == "no-store"
        key = result.json()["key"]
        assert key.startswith(f"rp{project}_")
        assert (await change("issue", discord_id=DISCORD, permissions=["stats"])).status_code == 422
        listing = await change()
        assert key not in listing.text and "digest" not in listing.text
        (row,) = listing.json()["grants"]
        assert set(row["permissions"]) == set(PERMISSIONS)
        assert row["discord_id"] == DISCORD and row["status"] == "pending"
        snapshot = await client.get("/api/dashboard")
        assert (
            snapshot.status_code == 200
            and DISCORD not in snapshot.text
            and key not in snapshot.text
        )
        result = await change("revoke", id=row["id"])
        assert result.json()["grants"][0]["status"] == "revoked"
        async with sessions.begin() as db:
            assert not await activate(db, project, 1, key)


async def test_invite_is_one_use_project_bound_and_expires(store):
    sessions, project = store
    async with sessions.begin() as db:
        key = await issue(db, project, DISCORD, ["stats"])
        assert not await activate(db, project + 1, 1, key)
        row = await db.scalar(select(TelegramGrant).where(TelegramGrant.project_id == project))
        assert row.digest and row.digest != key
        row.expires_at = func.now()
    async with sessions.begin() as db:
        assert not await activate(db, project, 1, key)
        key = await issue(db, project, DISCORD, ["stats"])

    async def consume(actor):
        async with sessions.begin() as db:
            return await activate(db, project, actor, key)

    granted = [g for g in await asyncio.gather(consume(1), consume(2)) if g]
    (grant,) = granted
    assert grant.digest is None
    async with sessions.begin() as db:
        assert not await access(db, project + 1, grant.chat_id)
        assert await access(db, project, grant.chat_id)
        await revoke(db, project, grant.id)
        assert not await access(db, project, grant.chat_id)
        assert not await activate(db, project, grant.chat_id, key)


async def test_bot_denies_legacy_groups_wrong_project_and_forged_callbacks(store):
    from app.core.config import TelegramSettings
    from app.crud.moderation_control import autoban_enabled, player_poll_seconds
    from app.models import TelegramSubscription
    from app.services.moderation.telegram_menu import DENIED, INVITE, route_update

    sessions, project = store
    actor = project + 10**10
    cfg = TelegramSettings(rustapp_project_id=project, _secrets_dir=None)
    msg = {
        "chat": {"id": actor, "type": "private"},
        "from": {"id": actor, "is_bot": False},
        "message_id": 7,
    }

    async def command(text):
        async with sessions.begin() as db:
            return await route_update(db, {"message": {**msg, "text": text}}, "bot", cfg)

    async def callback(data):
        async with sessions.begin() as db:
            return await route_update(
                db,
                {"callback_query": {"id": "1", "message": msg, "from": msg["from"], "data": data}},
                "bot",
                cfg,
            )

    async with sessions.begin() as db:
        db.add(TelegramSubscription(chat_id=actor))
        key = await issue(db, project, DISCORD, ["stats"])
        group = {**msg, "chat": {"id": -1, "type": "group"}, "text": f"/activate {key}"}
        assert await route_update(db, {"message": group}, "bot", cfg) is None
    for text in ("/start", "/activate", "Привет", "/menu", "/stop"):
        assert (await command(text)).view.text == INVITE
    assert "/activate" not in INVITE and len(INVITE) <= 200
    assert (await callback("autoban:off")).alert == INVITE
    reply = await command("/activate " + key)
    assert key not in str(reply) and "активирован" in reply.view.text
    assert "autoban" not in str(reply.view.keyboard) and "stats" in str(reply.view.keyboard)
    for data in (
        "autoban:off",
        "interval:10",
        "decisions",
        "bans",
        "decision:bans:1",
        "kd:ban:2",
        "kd:allow:3",
        "batch:review:4",
    ):
        assert (await callback(data)).alert == DENIED
    rights = (await callback("rights")).view
    assert PERMISSIONS["stats"] in rights.text and PERMISSIONS["ban"] not in rights.text
    assert (await callback("stats")).view is not None
    await command("/stop")
    assert (await callback("stats")).view is not None
    await command("/start")
    async with sessions.begin() as db:
        assert await autoban_enabled(db, project)
        assert await player_poll_seconds(db, project) == 150
        row = await access(db, project, actor)
        await revoke(db, project, row.id)
    assert (await callback("stats")).alert == INVITE
    assert (await command("/menu")).view.text == INVITE


async def test_revocation_removes_pending_cards_and_bans(store, authorize):
    from app.crud.moderation import now_ms
    from app.models import TelegramSubscription
    from app.models.moderation import TelegramKDNotice
    from app.services.moderation.kd_actions import process_card_action
    from app.services.moderation.kd_alerts import send_next_card

    sessions, project = store
    chat = project + 10**10
    async with sessions.begin() as db:
        grant = await authorize(db, project, chat)
        db.add(TelegramSubscription(chat_id=chat))
        await db.flush()
        for i in range(2):
            db.add(
                TelegramKDNotice(
                    project_id=project,
                    server_id=163,
                    steam_id="76561198000000000",
                    chat_id=chat,
                    created_at=now_ms(),
                    connected_at=i,
                    card="alert",
                    message_id=3 if i else None,
                    action="ban" if i else None,
                )
            )
    async with sessions.begin() as db:
        await revoke(db, project, grant.id)
    assert not await process_card_action(sessions, None, project, 163)
    assert not await send_next_card(sessions, None, None)
    async with sessions() as db:
        assert not await db.scalar(select(TelegramKDNotice).where(TelegramKDNotice.chat_id == chat))


async def test_cards_read_only_and_legacy_subscribers_are_filtered(store, authorize):
    import json

    from app.crud.moderation import now_ms
    from app.models import TelegramSubscription
    from app.services.moderation.facts import Session
    from app.services.moderation.kd_alerts import queue_registration_cards, send_next_card
    from app.services.moderation.subscriptions import unsubscribe

    sessions, project = store
    actor = project + 10**10
    async with sessions.begin() as db:
        await authorize(db, project, actor, ["cards"])
        await authorize(db, project, actor + 1, ["stats"])
        db.add_all(TelegramSubscription(chat_id=actor + i) for i in range(3))
        session = Session(
            project_id=project, server_id=163, steam_id="76561198000000000", connected_at=now_ms()
        )
        await queue_registration_cards(
            db,
            session,
            now_ms(),
            {"P18": {"settings": {"action": "review"}, "evidence": {"signed_at": 1549400400000}}},
        )

    def send(request):
        data = json.loads(request.content)
        assert data["chat_id"] == actor
        buttons = data["reply_markup"]["inline_keyboard"]
        assert len(buttons) == 1 and "url" in buttons[0][0]
        return httpx2.Response(200, json={"ok": True, "result": {"message_id": 4}})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(send)) as http:
        assert await send_next_card(sessions, http, SecretStr("test"))
        assert not await send_next_card(sessions, http, SecretStr("test"))
    async with sessions.begin() as db:
        for i in range(3):
            await unsubscribe(db, actor + i)


async def test_revoke_clears_only_the_selected_project(store, authorize):
    from app.models import TelegramSubscription
    from app.models.moderation import TelegramKDNotice

    sessions, project = store
    actor = project + 10**10
    async with sessions.begin() as db:
        grant = await authorize(db, project, actor)
        db.add(TelegramSubscription(chat_id=actor))
        await db.flush()
        other = await authorize(db, project + 1, actor)
        for pid in (project, project + 1):
            db.add(
                TelegramKDNotice(
                    project_id=pid,
                    server_id=163,
                    steam_id="76561198000000000",
                    chat_id=actor,
                    created_at=1,
                    connected_at=1,
                    card="alert",
                    action="ban",
                )
            )
    async with sessions.begin() as db:
        await revoke(db, project, grant.id)
        assert await db.get(TelegramSubscription, actor)
        assert await access(db, project + 1, actor)
        projects = await db.scalars(
            select(TelegramKDNotice.project_id).where(TelegramKDNotice.chat_id == actor)
        )
        assert list(projects) == [project + 1]
        await revoke(db, project + 1, other.id)
        assert not await db.get(TelegramSubscription, actor)


def test_spam_limit_separates_buttons_messages_and_accounts(monkeypatch):
    from app.services.moderation import telegram_throttle

    now = 100.0
    monkeypatch.setattr(telegram_throttle, "monotonic", lambda: now)
    throttle = telegram_throttle.UpdateThrottle()
    for kind, allowed in [("message", 6), ("callback_query", 12)]:
        event = {kind: {"from": {"id": 42}}}
        for _ in range(allowed):
            assert throttle.allow(event)
        assert not throttle.allow(event)
        assert throttle.allow({kind: {"from": {"id": 43}}})
    now += 10
    assert throttle.allow({"message": {"from": {"id": 42}}})
    assert throttle.allow({"callback_query": {"from": {"id": 42}}})


async def test_key_cooldown_shared_by_all_input_formats(store):
    from datetime import UTC, datetime, timedelta

    from app.core.config import TelegramSettings
    from app.models.moderation import TelegramActivationLimit
    from app.services.moderation.subscriptions import unsubscribe
    from app.services.moderation.telegram_menu import INVITE, route_update

    sessions, project = store
    actor = project + 10**10
    cfg = TelegramSettings(rustapp_project_id=project, _secrets_dir=None)
    async with sessions.begin() as db:
        key = await issue(db, project, DISCORD, ["stats"])

    async def send(value, who=actor):
        async with sessions.begin() as db:
            reply = await route_update(
                db,
                {
                    "message": {
                        "from": {"id": who, "is_bot": False},
                        "chat": {"id": who, "type": "private"},
                        "text": value,
                    }
                },
                "bot",
                cfg,
            )
            assert key not in str(reply)
            return reply.view.text

    bad = f"rp{project}_" + "x" * 32
    for prefix in ("", "/activate ", "/start ", "/activate@bot "):
        assert "Не удалось" in await send(prefix + bad)
    assert await send("Привет") == INVITE
    assert "15 мин" in await send(bad)
    async with sessions() as db:
        limit = await db.get(TelegramActivationLimit, (project, actor))
        assert limit.failures == 5
        end = limit.expires_at
    assert "15 мин" in await send(key)
    assert "Не удалось" in await send(bad, actor + 1)
    async with sessions.begin() as db:
        limit = await db.get(TelegramActivationLimit, (project, actor))
        assert limit.expires_at == end and not await access(db, project, actor)
        limit.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert "Ключ активирован" in await send(key)
    async with sessions.begin() as db:
        assert await access(db, project, actor)
        assert not await db.get(TelegramActivationLimit, (project, actor))
        await unsubscribe(db, actor)


async def test_concurrent_invalid_keys_count_once_each(store):
    from app.crud.telegram_access import try_activation

    sessions, project = store
    actor = project + 10**10

    async def fail():
        async with sessions.begin() as db:
            return await try_activation(db, project, actor, "rp0_invalid")

    results = await asyncio.gather(*(fail() for _ in range(5)))
    assert sorted(wait for _, wait in results) == [0, 0, 0, 0, 900]


async def test_owner_contact_directory_includes_unactivated_senders(store, monkeypatch):
    from app.core.config import TelegramSettings
    from app.crud.telegram_access import list_contacts
    from app.models import TelegramSubscription
    from app.services.moderation.telegram_menu import route_update

    sessions, project = store
    cfg = TelegramSettings(_secrets_dir=None, rustapp_project_id=project)
    secret = uuid4().hex
    for k, v in dict(
        dashboard_public=True,
        dashboard_project=project,
        dashboard_sessions=sessions,
        dashboard_updates=DashboardUpdates(),
        telegram_admin_token=SecretStr(secret),
    ).items():
        monkeypatch.setitem(app.state._state, k, v)
    actor = project + 10**10

    async def write(body, sender=actor, username="Guest_01", kind="private"):
        profile = dict(id=sender, type=kind, first_name="Visitor", username=username)
        async with sessions.begin() as db:
            return await route_update(
                db,
                {"message": {"from": dict(id=sender, is_bot=False), "chat": profile, **body}},
                "bot",
                cfg,
            )

    await write({"text": "/start"}, kind="group")
    await write({"text": "/start@otherbot"}, sender=actor + 1)
    await write({"text": "private message not to store"})
    async with sessions() as db:
        assert await access(db, project, actor) is None
        assert await db.get(TelegramSubscription, actor) is None
        assert (await list_contacts(db, project + 1, "", 1))["total"] == 0
    endpoint = "/api/dashboard/telegram-access"
    origin = "https://panel.example.com"
    headers = {"Origin": origin, "X-RustApp-Admin": secret}
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=origin
    ) as client:
        data = {"action": "contacts"}
        assert (
            await client.put(endpoint, headers={"Origin": origin}, json=data)
        ).status_code == 403

        async def directory(query="", page=1):
            response = await client.put(
                endpoint, headers=headers, json={**data, "query": query, "page": page}
            )
            assert response.headers["cache-control"] == "no-store"
            assert "private message not to store" not in response.text
            return response.json()

        first = await directory()
        assert first["total"] == 1
        row = first["items"][0]
        assert row["telegram_id"] == str(actor) and row["name"] == "Visitor"
        assert row["status"] == "none" and not row["subscribed"]
        assert (await directory("@guest_01"))["items"] == [row]
        assert not (await directory("%"))["items"]
        snapshot = await client.get("/api/dashboard")
        assert str(actor) not in snapshot.text and "Guest_01" not in snapshot.text
        await write({"photo": []}, username="Renamed")
        updated = (await directory("visitor"))["items"][0]
        assert updated["first_seen_at"] == row["first_seen_at"]
        assert updated["last_seen_at"] >= row["last_seen_at"] and updated["username"] == "Renamed"
        async with sessions.begin() as db:
            key = await issue(db, project, DISCORD, ["stats"])
        await write({"text": key})
        live = await directory(str(actor))
        assert key not in str(live) and live["items"][0]["status"] == "active"
        assert live["items"][0]["subscribed"]
        await write({"text": "/stop"}, username=None)
        stopped = (await directory())["items"][0]
        assert stopped["status"] == "active" and not stopped["subscribed"]
        assert stopped["username"] is None
        async with sessions.begin() as db:
            grant = await access(db, project, actor)
            await revoke(db, project, grant.id)
        assert (await directory())["items"][0]["status"] == "revoked"
        for i in range(1, 26):
            await write({"text": "/start"}, sender=actor + i)
        recent = await directory()
        assert recent["total"] == 26 and len(recent["items"]) == 25
        assert recent["items"][0]["telegram_id"] == str(actor + 25)
        assert (await directory(page=2))["items"][0]["telegram_id"] == str(actor)
