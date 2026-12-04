import asyncio
import json
import os
from uuid import uuid4

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import TelegramSubscription
from app.services.moderation.subscriptions import unsubscribe
from app.workers.notify_telegram import listen


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_bot_registers_chat_from_telegram_and_stops_on_command():
    chat_id = uuid4().int % (2**40) + 1
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    commands = iter([(50, "/start invite"), (51, "/stop")])
    replies = []

    async def telegram(request):
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content)
        if method == "getMe":
            return httpx2.Response(200, json={"ok": True, "result": {"username": "RustBot"}})
        if method == "getUpdates":
            assert payload["limit"] == 1 and payload["allowed_updates"] == ["message"]
            assert payload.get("offset") == (50 + len(replies) if replies else None)
            update = next(commands, None)
            if update is None:
                raise asyncio.CancelledError
            update_id, text = update
            message = {"chat": {"id": chat_id, "type": "private"}, "text": text}
            return httpx2.Response(
                200, json={"ok": True, "result": [{"update_id": update_id, "message": message}]}
            )
        assert method == "sendMessage" and payload["chat_id"] == chat_id
        replies.append(payload["text"])
        async with sessions() as db:
            subscription = await db.get(TelegramSubscription, chat_id)
            assert (subscription is not None) == (len(replies) == 1)
        return httpx2.Response(200, json={"ok": True, "result": {"message_id": len(replies)}})

    try:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(telegram)) as http:
            with pytest.raises(asyncio.CancelledError):
                async with asyncio.timeout(5):
                    await listen(sessions, http, SecretStr("123:test-token"))
        assert len(replies) == 2
        assert "Подписка включена" in replies[0]
        assert "Подписка отключена" in replies[1]
    finally:
        async with sessions.begin() as db:
            await unsubscribe(db, chat_id)
        await engine.dispose()
