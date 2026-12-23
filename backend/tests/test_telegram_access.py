import asyncio
import os
from uuid import uuid4

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.crud.telegram_access import access, activate, issue, revoke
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
        ]:
            assert (
                await change("issue", discord_id=discord, permissions=permissions)
            ).status_code == 422
        result = await change("issue", discord_id=DISCORD, permissions=["stats"])
        assert result.headers["cache-control"] == "no-store"
        key = result.json()["key"]
        assert key.startswith(f"rp{project}_")
        assert (await change("issue", discord_id=DISCORD, permissions=["stats"])).status_code == 422
        listing = await change()
        assert key not in listing.text and "digest" not in listing.text
        (row,) = listing.json()["grants"]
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
