import json
import os
from uuid import uuid4

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import TelegramSettings
from app.crud.moderation_control import project_patterns
from app.models import Decision, PlayerData, ReferenceBan, TelegramSubscription
from app.models.moderation import BatchNotice, RegistrationBatch
from app.services.moderation.evaluate import current_match, evaluate, outcome
from app.services.moderation.facts import Facts, Patterns, Session
from app.services.moderation.registration_alerts import send_next_batch
from app.services.moderation.registration_scan import Account, candidates, scan
from app.services.moderation.subscriptions import unsubscribe
from app.services.moderation.telegram_menu import route_update

START = 1600000000000
SID = 76561198000000000


def test_scan_requires_distinct_ips_and_bounds_entire_window():
    seeds = [Account(START + i * 30_000, seed=True, ip="192.0.2.1") for i in range(3)]
    assert not list(candidates(seeds))
    seeds[2].ip = "192.0.2.2"
    assert list(candidates(seeds)) == [(START // 1000, START // 1000 + 60)]
    seeds[2].signed += 1
    assert not list(candidates(seeds))


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_scan_unique_independent_bans_delivery_and_review(authorize):
    project = uuid4().int % (2**29) + 1
    chat = project + 10**10
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    try:
        async with sessions.begin() as db:
            await authorize(db, project, chat, ["batches"])
            db.add(TelegramSubscription(chat_id=chat))
            for i, origin in enumerate(
                (
                    "external",
                    "external",
                    "external",
                    "REG",
                    "P02",
                    "P18",
                    "rejected",
                    "inactive",
                    "other",
                    "clear",
                )
            ):
                sid = str(SID + i)
                signed = START + i * 1000
                player = {"steam_data": {"signed_at": signed}, "ip_details": {"provider": str(i)}}
                db.add(
                    PlayerData(
                        project_id=project,
                        steam_id=sid,
                        updated_at=START,
                        responses={"details": {"payload": {"player": player}}},
                    )
                )
                if origin == "clear":
                    continue
                if origin in ("REG", "P02", "P18", "rejected"):
                    db.add(
                        Decision(
                            project_id=project,
                            steam_id=sid,
                            server_id=163,
                            connected_at=START,
                            action="ban",
                            state="confirmed",
                            primary_pattern=origin,
                            external_id=i + 1,
                            matches={},
                            verdict="inconclusive" if i == 6 else None,
                        )
                    )
                db.add(
                    ReferenceBan(
                        project_id=project,
                        steam_id=sid,
                        ban_id=i + 1,
                        at=START + 60000,
                        signed_at=signed,
                        pirated=True,
                        eligible=True,
                        payload={
                            "computed_is_active": origin != "inactive",
                            "reason": "спам" if i == 8 else "Чит",
                            "ban_ip": f"192.0.2.{i + 1}",
                        },
                    )
                )
            db.add(
                ReferenceBan(
                    project_id=project,
                    steam_id=str(SID),
                    ban_id=100,
                    at=START + 50000,
                    signed_at=START,
                    pirated=True,
                    eligible=True,
                    payload={"computed_is_active": True, "reason": "Чит", "ban_ip": "192.0.2.10"},
                )
            )
            db.add(
                PlayerData(
                    project_id=project,
                    steam_id=str(SID + 10),
                    updated_at=START,
                    responses={
                        "browse-full": {"payload": {"steam_data": {"signed_at": START + 1500}}}
                    },
                )
            )
        query = select(RegistrationBatch).where(RegistrationBatch.project_id == project)
        async with sessions.begin() as db:
            await scan(db, project)
            await scan(db, project)
            row = (await db.scalars(query)).one()
            assert row.stats == dict(total=4, clear=1, seeds=3, ips=3, providers=3, issued=0)
            assert row.mode == "suggested" and row.end_s - row.start_s == 2
            key = row.id
            assert not (await project_patterns(db, project, Patterns())).P19.windows
            assert await db.get(BatchNotice, (key, chat))

        def telegram(request):
            msg = json.loads(request.content)
            assert msg["chat_id"] == chat and "Без активного бана: 1" in msg["text"]
            assert msg["parse_mode"] == "HTML" and "<pre>" in msg["text"]
            assert len(msg["reply_markup"]["inline_keyboard"]) == 3
            return httpx2.Response(200, json={"ok": True, "result": {"message_id": 7}})

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(telegram)) as http:
            assert await send_next_batch(sessions, http, SecretStr("test"))
            assert not await send_next_batch(sessions, http, SecretStr("test"))
        async with sessions.begin() as db:

            async def click(msg):
                reply = await route_update(
                    db,
                    {
                        "callback_query": {
                            "id": "a",
                            "message": {"chat": {"id": chat, "type": "private"}, "message_id": msg},
                            "from": {"id": chat, "is_bot": False},
                            "data": f"batch:review:{key}",
                        }
                    },
                    "bot",
                    TelegramSettings(rustapp_project_id=project, _secrets_dir=None),
                )
                return reply.alert

            assert "устарела" in await click(8)
            assert "Добавлено" in await click(7)
            assert "устарела" in await click(7)
            rules = await project_patterns(db, project, Patterns())
            session = Session(
                project_id=project,
                steam_id=str(SID),
                server_id=163,
                connected_at=START,
                is_license=False,
            )
            for gap in (-1, 0, 2999, 3000):
                facts = Facts(str(SID), session, START, False, START + gap, False, START, (), ())
                matches = evaluate(facts, rules, entry=True)
                if gap in (-1, 3000):
                    assert not matches
                    continue
                assert outcome(matches) == ("P19", "review")
                assert current_match("P19", matches["P19"], rules)
                assert not current_match("P19", matches["P19"], Patterns())
            await scan(db, project)
            assert (await db.scalars(query)).one().mode == "review"
    finally:
        async with sessions.begin() as db:
            await unsubscribe(db, chat)
        await engine.dispose()
