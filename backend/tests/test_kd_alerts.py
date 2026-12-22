import json
import os
from uuid import uuid4

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.crud.moderation import archive, now_ms, save_kill
from app.models import PlayerPlaytime, TelegramSubscription
from app.models.moderation import TelegramKDNotice as Notice
from app.services.moderation.facts import Kill, Session
from app.services.moderation.kd_alerts import high_kd, queue_kd_cards, send_next_card
from app.services.moderation.subscriptions import unsubscribe

SID = "76561198000000000"
MATE = "76561198000000001"


def test_kd_strictly_over_five():
    assert high_kd(6, 0) and high_kd(11, 2)
    assert not high_kd(5, 0) and not high_kd(10, 2)


@pytest.fixture
async def store():
    if not os.getenv("MODERATION_TEST_DB_URL"):
        pytest.skip("Требуется тестовая PostgreSQL")
    project = uuid4().int % (2**29) + 1
    chat = project + 10**10
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    try:
        async with sessions.begin() as db:
            db.add_all([TelegramSubscription(chat_id=chat), TelegramSubscription(chat_id=-chat)])
        yield sessions, project, chat
    finally:
        async with sessions.begin() as db:
            for key in [chat, -chat]:
                await unsubscribe(db, key)
        await engine.dispose()


async def test_kd_private_delivery_dedup_and_contents(store):
    sessions, project, chat = store
    now = now_ms()
    session = Session(project_id=project, server_id=163, steam_id=SID, connected_at=now - 120000)
    async with sessions.begin() as db:
        db.add(
            PlayerPlaytime(
                project_id=project,
                steam_id=SID,
                annual_ms=600000,
                annual_before=session.connected_at,
                live_started_at=session.connected_at,
                live_ms=120000,
                live_session_key=session.connected_at,
            )
        )
        await archive(
            db,
            project,
            SID,
            "details",
            {
                "player": {
                    "steam_name": "Стрелок",
                    "team": [SID, MATE],
                    "ip": "192.0.2.1",
                    "ip_details": {"provider": "ISP", "city": "Город"},
                },
                "entity": {"seconds_connected": 120},
            },
        )
        await archive(db, project, SID, "checks", {"total": 2})
        await archive(db, project, SID, "reports", {"total": 1, "results": [{"reason": "Чит"}]})
        await archive(
            db,
            project,
            SID,
            "kill-feed",
            {
                "results": [
                    {
                        "id": 222,
                        "project_id": project,
                        "target": {"steam_id": SID},
                        "initiator": {"steam_id": MATE},
                        "created_at": now - 1,
                        "weapon": "pistol.eoka",
                    }
                ]
            },
        )
        for i in range(7):
            kill = Kill(
                id=i,
                created_at=now - i,
                victim=MATE,
                weapon="hatchet" if i == 0 else "rifle.ak",
                head=False,
                head_hits_only=0,
                distance=14,
            )
            await save_kill(db, project, 163, SID, kill, {})
            if i == 5:
                await queue_kd_cards(db, session, now)
                assert not await db.scalar(select(Notice).where(Notice.project_id == project))
        await queue_kd_cards(db, session, now)
        await queue_kd_cards(db, session, now)

    def telegram(request):
        message = json.loads(request.content)
        assert message["chat_id"] == chat
        for text in [
            "6.00",
            "6 убийств / 1",
            "Стрелок",
            MATE,
            "ISP",
            "Город",
            "12 мин",
            "02 мин",
            "Проверки: 2",
            "Чит",
            "rifle.ak",
            "pistol.eoka",
        ]:
            assert text in message["text"]
        assert "192.0.2.1" not in message["text"]
        keys = message["reply_markup"]["inline_keyboard"]
        assert keys[0][0]["url"].endswith(SID)
        assert keys[1][0]["callback_data"].startswith("kd:ban:")
        assert keys[2][0]["callback_data"].startswith("kd:allow:")
        return httpx2.Response(200, json={"ok": True, "result": {"message_id": 7}})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(telegram)) as http:
        assert await send_next_card(sessions, http, SecretStr("test"))
        assert not await send_next_card(sessions, http, SecretStr("test"))
