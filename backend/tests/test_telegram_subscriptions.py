import asyncio
import json
import os
from uuid import uuid4

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import TelegramSettings
from app.models import TelegramSubscription
from app.services.moderation.subscriptions import fill_missing_subscriber_names, unsubscribe
from app.workers.notify_telegram import listen


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_fills_names_for_existing_subscriptions():
    chat_id = uuid4().int % (2**40) + 1
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)

    def telegram(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path.endswith("/getChat")
        assert json.loads(request.content) == {"chat_id": chat_id}
        return httpx2.Response(
            200,
            json={"ok": True, "result": {"id": chat_id, "type": "private", "first_name": "Иван"}},
        )

    try:
        async with sessions.begin() as db:
            subscriber = TelegramSubscription(chat_id=chat_id)
            db.add(subscriber)
            await db.flush()
            subscription = subscriber.dashboard_id, subscriber.subscribed_at
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(telegram)) as http:
            await fill_missing_subscriber_names(sessions, http, SecretStr("test"))
        async with sessions() as db:
            current = await db.get(TelegramSubscription, chat_id)
            assert current.display_name == "Иван"
            assert (current.dashboard_id, current.subscribed_at) == subscription
    finally:
        async with sessions.begin() as db:
            await unsubscribe(db, chat_id)
        await engine.dispose()


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_bot_registers_chat_from_telegram_and_stops_on_command():
    chat_id = uuid4().int % (2**40) + 1
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    commands = iter([(50, "/start invite"), (51, "/start"), (52, "/stop")])
    replies = []
    subscription_keys = []

    async def telegram(request):
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content)
        if method == "getMe":
            return httpx2.Response(200, json={"ok": True, "result": {"username": "RustBot"}})
        if method == "getUpdates":
            assert payload["limit"] == 1
            assert payload["allowed_updates"] == ["message", "callback_query"]
            assert payload.get("offset") == (50 + len(replies) if replies else None)
            update = next(commands, None)
            if update is None:
                raise asyncio.CancelledError
            update_id, text = update
            name = "Игрок" if update_id == 50 else "Новое имя"
            message = {
                "chat": {"id": chat_id, "type": "private", "first_name": name},
                "from": {"id": chat_id, "is_bot": False},
                "text": text,
            }
            return httpx2.Response(
                200, json={"ok": True, "result": [{"update_id": update_id, "message": message}]}
            )
        assert method == "sendMessage" and payload["chat_id"] == chat_id
        replies.append(payload["text"])
        async with sessions() as db:
            subscription = await db.get(TelegramSubscription, chat_id)
            assert (subscription is not None) == (len(replies) < 3)
            if subscription is not None:
                subscription_keys.append((subscription.dashboard_id, subscription.subscribed_at))
                assert subscription.display_name == ("Игрок" if len(replies) == 1 else "Новое имя")
        return httpx2.Response(200, json={"ok": True, "result": {"message_id": len(replies)}})

    try:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(telegram)) as http:
            with pytest.raises(asyncio.CancelledError):
                async with asyncio.timeout(5):
                    await listen(sessions, http, SecretStr("123:test-token"), TelegramSettings())
        assert len(replies) == 3 and subscription_keys[0] == subscription_keys[1]
        assert "Подписка включена" in replies[0]
        assert "Управление RustApp" in replies[0]
        assert "Подписка отключена" in replies[2]
    finally:
        async with sessions.begin() as db:
            await unsubscribe(db, chat_id)
        await engine.dispose()
