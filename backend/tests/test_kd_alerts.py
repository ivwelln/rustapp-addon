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
async def store(authorize):
    if not os.getenv("MODERATION_TEST_DB_URL"):
        pytest.skip("Требуется тестовая PostgreSQL")
    project = uuid4().int % (2**29) + 1
    chat = project + 10**10
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    try:
        async with sessions.begin() as db:
            await authorize(db, project, chat)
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
                    "steam_data": {
                        "rust_hours_total": 143,
                        "ban_data": {"vac_ban": {"count": 2}, "community_ban": False},
                    },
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
            "Высокий K/D · 6</b>",
            "Убийства: <b>6</b>   Смерти: <b>1</b>",
            "<blockquote expandable>",
            "МСК",
            "Стрелок",
            MATE,
            "ISP",
            "Город",
            "143 ч",
            "VAC: 2",
            "На проекте за год: 12 мин",
            "Сессия: 2 мин",
            "Проверки: 2",
            "Чит",
            "rifle.ak",
            "pistol.eoka",
        ]:
            assert text in message["text"]
        assert message["parse_mode"] == "HTML"
        assert message["text"].startswith("<b>") and "6.00" not in message["text"]
        assert "192.0.2.1" not in message["text"]
        keys = message["reply_markup"]["inline_keyboard"]
        assert keys[0][0]["url"].endswith(SID)
        assert keys[1][0]["callback_data"].startswith("kd:ban:")
        assert keys[2][0]["callback_data"].startswith("kd:allow:")
        return httpx2.Response(200, json={"ok": True, "result": {"message_id": 7}})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(telegram)) as http:
        assert await send_next_card(sessions, http, SecretStr("test"))
        assert not await send_next_card(sessions, http, SecretStr("test"))


@pytest.mark.parametrize(
    "case",
    [
        "ban",
        "registration",
        "allow",
        "active_ban",
        "active_allow",
        "timeout",
        "bad_history",
        "reject",
    ],
)
async def test_manual_actions(store, case):
    from app.clients.rustapp.client import RustAppClient, create_rustapp_http_client
    from app.core.config import Settings, TelegramSettings
    from app.crud.moderation import set_manual_whitelist
    from app.crud.moderation_control import set_autoban
    from app.crud.players import whitelisted
    from app.models import Decision, ReferenceBan
    from app.services.moderation.bans import reconcile
    from app.services.moderation.kd_actions import process_card_action
    from app.services.moderation.notifications import send_next_notification
    from app.services.moderation.telegram_menu import route_update

    sessions, project, chat = store
    cfg = Settings(rustapp_access_token="test", rustapp_project_id=project, _secrets_dir=None)
    settings = TelegramSettings(rustapp_project_id=project, _secrets_dir=None)
    now = now_ms()
    async with sessions.begin() as db:
        await set_autoban(db, project, False)
        card = Notice(
            project_id=project,
            server_id=163,
            steam_id=SID,
            connected_at=now - 120000,
            created_at=now,
            chat_id=chat,
            kind="registration" if case == "registration" else "kd",
            card="alert",
            message_id=44,
        )
        db.add(card)
        await db.flush()
        key = card.id
        if case in ("ban", "timeout"):
            await set_manual_whitelist(db, project, SID, True)

    async def click(action, actor=chat, msg=44):
        async with sessions.begin() as db:
            reply = await route_update(
                db,
                {
                    "callback_query": {
                        "id": "test",
                        "message": {"chat": {"id": actor, "type": "private"}, "message_id": msg},
                        "from": {"id": actor, "is_bot": False},
                        "data": f"kd:{action}:{key}",
                    }
                },
                "bot",
                settings,
            )
            return reply.alert

    assert "нужна активация" in await click("ban", actor=chat + 1)
    assert "недоступна" in await click("ban", msg=45)
    action = "allow" if "allow" in case else "ban"
    assert "Проверяем" in await click(action)
    assert "уже принято" in await click("ban")
    sent = []

    def rust(request):
        if request.url.path == "/ban/browse":
            assert request.url.params["steam_id"] == SID
            rows = []
            if case.startswith("active"):
                rows = [dict(id=20, steam_id=SID, project_id=project, computed_is_active=True)]
            if case == "bad_history":
                rows = [dict(id=20, steam_id=MATE, project_id=project, computed_is_active=False)]
            return httpx2.Response(200, json={"results": rows, "page": 0, "limit": 50})
        if request.url.path.endswith("/details"):
            return httpx2.Response(
                200,
                json={
                    "player": dict(
                        project_id=project,
                        steam_id=SID,
                        created_at=now - 200000,
                        ip="192.0.2.1",
                        team=[MATE],
                        last_no_license=False,
                    )
                },
            )
        assert request.method == "PUT" and request.url.path == f"/players/{SID}/ban"
        payload = json.loads(request.content)
        assert payload["override_broadcast"] is True
        body = payload["bans"][0]
        assert body["reason"] == "Чит" and body["comment"].endswith(" | Заблокирован по оповещению")
        assert body["steam_id"] == SID and body["ban_ip"] == "192.0.2.1"
        sent.append(body)
        if case == "timeout":
            raise httpx2.ReadTimeout("timeout")
        return httpx2.Response(403 if case == "reject" else 200, json={})

    replies = []

    def telegram(request):
        replies.append(json.loads(request.content)["text"])
        return httpx2.Response(200, json={"ok": True, "result": {"message_id": 32}})

    token = SecretStr("test")
    async with (
        create_rustapp_http_client(cfg, transport=httpx2.MockTransport(rust)) as http,
        httpx2.AsyncClient(transport=httpx2.MockTransport(telegram)) as tg,
    ):
        client = RustAppClient(http)
        await process_card_action(sessions, client, project, 163)
        assert await send_next_card(sessions, tg, token)
        async with sessions() as db:
            assert await whitelisted(db, project, SID) == (case in ("ban", "timeout", "allow"))
        if case.startswith("active") or case == "bad_history":
            assert not sent
            assert ("уже заблокирован" if case.startswith("active") else "Не удалось") in replies[
                -1
            ]
            return
        if case == "allow":
            assert "добавлен" in replies[-1]
            await click("allow")
            await process_card_action(sessions, client, project, 163)
            assert await send_next_card(sessions, tg, token)
            assert "уже в белом" in replies[-1] and not sent
            return
        if case == "reject":
            assert "не принял" in replies[-1]
            return
        await click("ban")
        await process_card_action(sessions, client, project, 163)
        assert len(sent) == 1
        async with sessions.begin() as db:
            row = await db.scalar(select(Decision).where(Decision.project_id == project))
            pattern = "REG" if case == "registration" else "KD"
            assert row.primary_pattern == pattern and row.state == "sending"
            assert f":{pattern} |" in sent[0]["comment"]
            db.add(
                ReferenceBan(
                    project_id=project,
                    ban_id=555,
                    steam_id=SID,
                    at=now,
                    pirated=True,
                    eligible=True,
                    payload={**sent[0], "computed_is_active": True, "id": 555},
                )
            )
            await reconcile(db, client, project, 163, cached_only=True)
            assert row.state == "confirmed"
        assert await send_next_notification(sessions, tg, token)
        assert "по оповещению" in replies[-1] and "Подтверждён RustApp" in replies[-1]


async def test_registration_card_needs_no_kills_and_is_deduplicated(store):
    from app.services.moderation.evaluate import evaluate, outcome
    from app.services.moderation.facts import Facts, Patterns
    from app.services.moderation.kd_alerts import queue_registration_cards

    sessions, project, chat = store
    now = now_ms()
    session = Session(
        project_id=project, server_id=163, steam_id=SID, connected_at=now, is_license=False
    )
    facts = Facts(SID, session, now, False, 1549400400000, False, now, (), ())
    matches = evaluate(facts, Patterns.model_validate({"P18": {"action": "ban"}}), entry=True)
    assert outcome(matches) == ("P18", "review")
    async with sessions.begin() as db:
        for _ in range(2):
            await queue_registration_cards(db, session, now, matches)
        card = (await db.scalars(select(Notice).where(Notice.project_id == project))).one()
        assert card.chat_id == chat and card.kind == "registration" and card.action is None
        assert "06.02.2019 00:00:00 МСК" in card.card and "P18" in card.card and SID in card.card

    def telegram(request):
        msg = json.loads(request.content)
        assert "Возможный авторег" in msg["text"] and "Убийства: <b>0</b>" in msg["text"]
        assert "Последние убийства" not in msg["text"] and "Высокий K/D" not in msg["text"]
        assert msg["text"].count("06.02.2019 00:00:00") == 1
        keys = msg["reply_markup"]["inline_keyboard"]
        assert keys[0][0]["url"].endswith(SID)
        assert keys[1][0]["callback_data"].startswith("kd:ban:")
        assert keys[2][0]["callback_data"].startswith("kd:allow:")
        return httpx2.Response(200, json={"ok": True, "result": {"message_id": 8}})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(telegram)) as http:
        assert await send_next_card(sessions, http, SecretStr("test"))
        assert not await send_next_card(sessions, http, SecretStr("test"))


@pytest.mark.parametrize(
    "case",
    [
        "registration",
        "kd",
        "no-right",
        "other-project",
        "other-server",
        "six",
        "five",
        "empty",
        "alkad-failed",
        "upload-failed",
        "reply",
    ],
)
async def test_alkad_delivery(store, case):
    from datetime import UTC, datetime

    from app.clients.alkad import Alkad
    from app.core.config import TelegramSettings
    from app.models.moderation import TelegramGrant

    sessions, project, chat = store
    async with sessions.begin() as db:
        if case == "no-right":
            grant = await db.scalar(select(TelegramGrant).where(TelegramGrant.chat_id == chat))
            grant.permissions = ["cards"]
        db.add(
            Notice(
                project_id=project,
                server_id=163,
                steam_id=SID,
                chat_id=chat,
                created_at=now_ms(),
                connected_at=now_ms() - 30000,
                card="test",
                kind="registration" if case == "registration" else "kd",
                message_id=42 if case == "reply" else None,
                reply="ok" if case == "reply" else None,
            )
        )
    calls = []
    count = {"registration": 1, "six": 6, "five": 5}.get(case, 2)

    def respond(request):
        path = request.url.path.split("/")[-1]
        calls.append(path)
        if path == "batch":
            if case == "alkad-failed":
                return httpx2.Response(403)
            items = [
                dict(
                    steam_id=SID,
                    created_at=datetime.now(UTC).isoformat(),
                    url=f"https://panel.alkad.org/pic{i}?signature=secret",
                )
                for i in range(count)
            ]
            return httpx2.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "0",
                            "status": 200,
                            "data": {"items": [] if case == "empty" else items},
                        }
                    ]
                },
            )
        if path.startswith("pic"):
            return httpx2.Response(200, content=b"\xff\xd8\xff" + path.encode())
        assert request.url.host == "api.telegram.org"
        if path == "sendMessage":
            payload = json.loads(request.content)
            assert payload["chat_id"] == chat
            if case != "reply":
                assert "parse_mode" not in payload  # legacy plain-text card from the queue
                keys = payload["reply_markup"]["inline_keyboard"]
                assert keys[0][0]["url"].endswith(SID)
                buttons = [b for row in keys for b in row if "Обновить скриншоты" in b["text"]]
                if case in ("no-right", "other-project", "other-server"):
                    assert not buttons
                else:
                    assert buttons[0]["callback_data"].startswith("kd:shots:")
            return httpx2.Response(200, json={"ok": True, "result": {"message_id": 42}})
        assert request.headers["content-type"].startswith("multipart/form-data;")
        data = request.content
        assert b"signature" not in data and b"alkad-key" not in data
        assert b'"message_id": 42' in data and SID.encode() in data
        assert b'name="protect_content"\r\n\r\ntrue' in data
        assert data.count(b"\xff\xd8\xffpic") == count
        if count > 1:
            assert all(f"attach://photo{i}".encode() in data for i in range(count))
        if case == "upload-failed":
            return httpx2.Response(400)
        return httpx2.Response(200, json={"ok": True, "result": []})

    cfg = TelegramSettings(
        _secrets_dir=None,
        alkad_access_token="alkad-key",
        alkad_server_uuid=uuid4(),
        rustapp_project_id=project + int(case == "other-project"),
        moderation_server_id=164 if case == "other-server" else 163,
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        api = Alkad.configured(http, cfg)
        assert await send_next_card(sessions, http, SecretStr("test"), api)
        assert not await send_next_card(sessions, http, SecretStr("test"), api)
    if case in ("no-right", "other-project", "other-server", "reply"):
        assert calls == ["sendMessage"]
    elif case in ("alkad-failed", "empty"):
        assert calls == ["batch", "sendMessage"]
    elif case == "registration":
        assert calls == ["batch", "pic0", "sendMessage", "sendPhoto"]
    else:
        assert calls[0] == "batch" and sorted(calls[1:-2]) == [f"pic{i}" for i in range(count)]
        assert calls[-2:] == ["sendMessage", "sendMediaGroup"]


@pytest.mark.parametrize("case", ["ok", "empty", "expired", "denied", "revoked", "stop"])
async def test_manual_screenshot_refresh(store, case):
    from datetime import UTC, datetime

    from app.clients.alkad import Alkad
    from app.core.config import TelegramSettings
    from app.models.moderation import TelegramGrant
    from app.services.moderation.kd_alerts import ScreenshotRefreshes
    from app.services.moderation.telegram_menu import route_update

    sessions, project, chat = store
    cfg = TelegramSettings(
        _secrets_dir=None,
        alkad_access_token="api-test",
        alkad_server_uuid=uuid4(),
        rustapp_project_id=project,
    )
    async with sessions.begin() as db:
        if case == "denied":
            grant = await db.scalar(select(TelegramGrant).where(TelegramGrant.chat_id == chat))
            grant.permissions = ["cards"]
        card = Notice(
            project_id=project,
            server_id=163,
            steam_id=SID,
            chat_id=chat,
            created_at=now_ms() - (86400000 if case == "expired" else 0),
            connected_at=now_ms() - 90000,
            card="alert",
            message_id=77,
        )
        db.add(card)
        await db.flush()
        key = card.id

    async def click(msg=77, sender=chat):
        async with sessions.begin() as db:
            reply = await route_update(
                db,
                {
                    "callback_query": {
                        "id": "query",
                        "from": {"id": sender, "is_bot": False},
                        "message": {"chat": {"id": sender, "type": "private"}, "message_id": msg},
                        "data": f"kd:shots:{key}",
                    }
                },
                "bot",
                cfg,
                queue,
            )
            assert reply.query_id == "query" and reply.view is None
            return reply.alert

    calls = []

    async def respond(request):
        path = request.url.path.split("/")[-1]
        calls.append(path)
        if path == "batch":
            assert json.loads(request.content)["requests"][0]["path"].endswith(SID)
            items = (
                []
                if case == "empty"
                else [
                    dict(
                        steam_id=SID,
                        created_at=datetime.now(UTC).isoformat(),
                        url="https://panel.alkad.org/pic",
                    )
                ]
            )
            return httpx2.Response(
                200, json={"results": [{"id": "0", "status": 200, "data": {"items": items}}]}
            )
        if path == "pic":
            if case == "stop":
                async with sessions.begin() as db:
                    await unsubscribe(db, chat)
            return httpx2.Response(200, content=b"\xff\xd8\xffnew")
        if path == "sendPhoto":
            assert b"\xff\xd8\xffnew" in request.content and b'"message_id": 77' in request.content
        else:
            payload = json.loads(request.content)
            assert (
                payload["reply_parameters"] == {"message_id": 77}
                and "Нет доступных" in payload["text"]
            )
        return httpx2.Response(200, json={"ok": True, "result": {"message_id": 78}})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        api = Alkad.configured(http, cfg)
        api.cache[SID] = ()
        queue = ScreenshotRefreshes(api)
        assert "активация" in await click(sender=chat + 1)
        if case == "denied":
            assert "недоступно" in await click()
            assert not queue.pending
            return
        assert "устарела" in await click(msg=78)
        if case == "expired":
            assert "устарела" in await click()
            assert not queue.pending
            return
        assert "Запрашиваю" in await click()
        assert "30 секунд" in await click()
        if case == "revoked":
            async with sessions.begin() as db:
                grant = await db.scalar(select(TelegramGrant).where(TelegramGrant.chat_id == chat))
                grant.revoked_at = datetime.now(UTC)
        await queue.send_next(sessions, http, SecretStr("test"))
        assert not queue.pending
    assert (
        calls
        == {
            "ok": ["batch", "pic", "sendPhoto"],
            "empty": ["batch", "sendMessage"],
            "revoked": [],
            "stop": ["batch", "pic"],
        }[case]
    )
