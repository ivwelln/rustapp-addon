import json
import os
from uuid import uuid4

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.clients.rustapp.client import RustAppClient, create_rustapp_http_client
from app.clients.rustapp.exceptions import RustAppHTTPError, RustAppTimeoutError
from app.clients.rustapp.moderation import read, response_issue
from app.clients.telegram import TelegramError
from app.core.config import Settings
from app.models.moderation import TelegramRustAppAlert, TelegramSubscription
from app.services.moderation.notifications import send_next_alert
from app.services.moderation.subscriptions import unsubscribe


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_alert_delivery_deduplicates_and_redacts_rustapp_errors(authorize):
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    chat = uuid4().int % (2**40) + 1
    project = uuid4().int % (2**29) + 1
    token = SecretStr(uuid4().hex)
    cfg = Settings(rustapp_project_id=project, rustapp_access_token=token, _secrets_dir=None)
    sid = "76561198000000000"
    path = f"/players/{sid}/details"
    messages = []
    requests = []
    responses = iter(
        [
            httpx2.Response(
                200,
                json={
                    "player": {
                        "status": "offline",
                        "steam_id": sid,
                        "project_id": project,
                        "created_at": 1,
                    }
                },
            ),
            httpx2.Response(503, text="private"),
            httpx2.Response(503),
            httpx2.Response(503),
            httpx2.Response(200, text="not JSON"),
            httpx2.Response(200, json={"player": {"status": "online"}}),
            httpx2.ReadTimeout("private"),
            httpx2.Response(429, headers={"Retry-After": "42"}),
        ]
    )

    def rustapp(request):
        requests.append(request)
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    def telegram(request):
        assert request.url.path.endswith("/sendMessage")
        body = json.loads(request.content)
        assert body["chat_id"] == chat and body["parse_mode"] == "HTML"
        messages.append(body["text"])
        if len(messages) == 1:
            return httpx2.Response(502)
        return httpx2.Response(200, json={"ok": True, "result": {"message_id": 123}})

    try:
        async with sessions.begin() as db:
            await authorize(db, project, chat, ["errors"])
            db.add(TelegramSubscription(chat_id=chat))
        async with (
            create_rustapp_http_client(
                cfg, request_log=sessions, transport=httpx2.MockTransport(rustapp)
            ) as http,
            httpx2.AsyncClient(transport=httpx2.MockTransport(telegram)) as tg,
        ):
            client = RustAppClient(http)
            await read(client, path)
            assert not await send_next_alert(sessions, tg, token)
            with pytest.raises(RustAppHTTPError):
                await read(client, path, ip="192.0.2.1")
            with pytest.raises(TelegramError):
                await send_next_alert(sessions, tg, token)
            assert await send_next_alert(sessions, tg, token)
            assert (
                "HTTP 503" in messages[-1]
                and "GET court.rustapp.io/players/{steam_id}/details" in messages[-1]
            )
            for i in (1, 2):
                with pytest.raises(RustAppHTTPError):
                    await read(client, f"/players/{int(sid) + i}/details")
            assert not await send_next_alert(sessions, tg, token)
            async with sessions.begin() as db:
                await db.execute(
                    update(TelegramRustAppAlert)
                    .where(TelegramRustAppAlert.chat_id == chat)
                    .values(due_at=func.now())
                )
            assert await send_next_alert(sessions, tg, token)
            assert "Случаев: 2" in messages[-1]
            with pytest.raises(ValueError):
                await read(client, path)
            await read(client, path)
            with pytest.raises(RustAppTimeoutError):
                await client.put_player_ban(sid, {})
            for _ in range(2):
                with pytest.raises(RustAppHTTPError) as exc:
                    await read(client, path)
                assert exc.value.status_code == 429
            assert len(requests) == 8  # The second 429 was local, not another HTTP response.
            for _ in range(4):
                assert await send_next_alert(sessions, tg, token)
            assert not await send_next_alert(sessions, tg, token)
            text = "\n".join(messages)
            for expected in (
                "неверный формат",
                "seconds_connected",
                "Тайм-аут",
                "PUT",
                "HTTP 429",
                "Retry-After: 42 с",
            ):
                assert expected in text
            assert sum("HTTP 429" in msg and "Случаев: 1" in msg for msg in messages) == 1
            for secret in (sid, "192.0.2.1", "private", token.get_secret_value()):
                assert secret not in text
        async with sessions.begin() as db:
            await unsubscribe(db, chat)
            assert not await db.scalar(
                select(TelegramRustAppAlert).where(TelegramRustAppAlert.chat_id == chat)
            )
    finally:
        async with sessions.begin() as db:
            await unsubscribe(db, chat)
        await engine.dispose()


def test_incomplete_player_responses():
    assert response_issue("/players/123/stats", {"playTime": {}}, {})
    assert response_issue("/players/123/kill-feed", {"page": 0}, {})
    assert response_issue("/ban/browse", {"page": 1, "results": []}, {"page": 1}) is None
    assert response_issue("/players/123/checks", {"total": 0}, {}) is None
