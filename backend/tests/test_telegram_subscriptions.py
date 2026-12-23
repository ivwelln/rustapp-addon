import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import TelegramSettings
from app.crud.telegram_access import issue
from app.models import TelegramSubscription
from app.services.moderation.subscriptions import refresh_subscriber_profiles, unsubscribe
from app.workers.notify_telegram import listen


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_refresh_fills_missing_names_and_updates_existing_profiles():
    chat_id = uuid4().int % (2**40) + 1
    now = datetime.now(UTC)
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    profiles = {
        chat_id: {"type": "private", "first_name": "Иван", "username": "ivan_rust"},
        chat_id + 1: {"type": "supergroup", "title": "Переименованная группа"},
    }
    calls = []

    def telegram(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path.endswith("/getChat")
        requested_id = json.loads(request.content)["chat_id"]
        calls.append(requested_id)
        if requested_id not in profiles:
            return httpx2.Response(403, json={"ok": False})
        return httpx2.Response(
            200, json={"ok": True, "result": {"id": requested_id, **profiles[requested_id]}},
        )

    try:
        async with sessions.begin() as db:
            first = TelegramSubscription(chat_id=chat_id)
            db.add_all((
                first,
                TelegramSubscription(
                    chat_id=chat_id + 1, display_name="Старое имя", username="old_handle",
                ),
                TelegramSubscription(
                    chat_id=chat_id + 2, display_name="Скрытый чат", username="last_known",
                    profile_checked_at=now - timedelta(days=2),
                ),
            ))
            await db.flush()
            subscription = first.dashboard_id, first.subscribed_at
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(telegram)) as http:
            await refresh_subscriber_profiles(sessions, http, SecretStr("test"))
            await refresh_subscriber_profiles(sessions, http, SecretStr("test"))
        assert sorted(calls) == [chat_id, chat_id + 1, chat_id + 2]
        async with sessions() as db:
            first = await db.get(TelegramSubscription, chat_id)
            renamed = await db.get(TelegramSubscription, chat_id + 1)
            inaccessible = await db.get(TelegramSubscription, chat_id + 2)
            assert (first.display_name, first.username) == ("Иван", "ivan_rust")
            assert (first.dashboard_id, first.subscribed_at) == subscription
            assert (renamed.display_name, renamed.username) == ("Переименованная группа", None)
            assert (inaccessible.display_name, inaccessible.username) == (
                "Скрытый чат", "last_known",
            )
            assert all(row.profile_checked_at >= now for row in (first, renamed, inaccessible))
    finally:
        async with sessions.begin() as db:
            for key in range(chat_id, chat_id + 3):
                await unsubscribe(db, key)
        await engine.dispose()


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_bot_registers_chat_from_telegram_and_stops_on_command():
    chat_id = uuid4().int % (2**40) + 1
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    settings = TelegramSettings(rustapp_project_id=uuid4().int % (2**29) + 1, _secrets_dir=None)
    async with sessions.begin() as db:
        key = await issue(db, settings.rustapp_project_id, "123456789012345678", ["stats"])
    commands = iter([(50, f"  {key}\n"), (51, "/start"), (52, "/stop")])
    replies = []
    subscription_keys = []
    deleted = []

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
                "chat": {"id": chat_id, "type": "private", "first_name": name,
                         "username": "player_rust"},
                "from": {"id": chat_id, "is_bot": False},
                "text": text,
                "message_id": update_id,
            }
            return httpx2.Response(
                200, json={"ok": True, "result": [{"update_id": update_id, "message": message}]}
            )
        if method == "deleteMessage":
            deleted.append(payload)
            return httpx2.Response(200, json={"ok": True, "result": True})
        assert method == "sendMessage" and payload["chat_id"] == chat_id
        replies.append(payload["text"])
        async with sessions() as db:
            subscription = await db.get(TelegramSubscription, chat_id)
            assert (subscription is not None) == (len(replies) < 3)
            if subscription is not None:
                subscription_keys.append((subscription.dashboard_id, subscription.subscribed_at))
                assert subscription.display_name == ("Игрок" if len(replies) == 1 else "Новое имя")
                assert subscription.username == "player_rust"
                assert subscription.profile_checked_at
        return httpx2.Response(200, json={"ok": True, "result": {"message_id": len(replies)}})

    try:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(telegram)) as http:
            with pytest.raises(asyncio.CancelledError):
                async with asyncio.timeout(5):
                    await listen(sessions, http, SecretStr("123:test-token"), settings)
        assert len(replies) == 3 and subscription_keys[0] == subscription_keys[1]
        assert deleted == [{"chat_id": chat_id, "message_id": 50}]
        assert key not in str(replies)
        assert "Подписка включена" in replies[0]
        assert "Управление RustApp" in replies[0]
        assert "Подписка отключена" in replies[2]
    finally:
        async with sessions.begin() as db:
            await unsubscribe(db, chat_id)
        await engine.dispose()


def test_notification_supports_newer_or_incomplete_rule_evidence():
    from app.models import Decision
    from app.services.moderation.notifications import format_ban_message

    for pattern in ("P99", "P17"):
        row = Decision(
            id=111, steam_id="76561198000000000", project_id=1, server_id=163,
            external_id=34, primary_pattern=pattern, matches={pattern: {"at": 123}},
        )
        text = format_ban_message(row, "Игрок")
        assert pattern in text and "#111" in text and "в панели" in text
