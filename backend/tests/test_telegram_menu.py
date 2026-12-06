import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx2
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import TelegramSettings
from app.crud.moderation_control import autoban_enabled, player_poll_seconds
from app.models import Decision, RustAppRequest
from app.services.moderation import telegram_menu
from app.services.moderation.facts import Patterns
from app.services.moderation.telegram_menu import RESTRICTED, route_update
from app.workers.notify_telegram import listen

ADMIN = 1234
GUEST = 4321
ADMIN_ENV = "APP_TELEGRAM_ADMIN_USER_IDS"


def message(text, user=ADMIN, *, chat_type="private", chat_id=None):
    return {"message": {
        "chat": {"id": user if chat_id is None else chat_id, "type": chat_type},
        "from": {"id": user, "is_bot": False},
        "text": text,
    }}


def callback(action, user=ADMIN, *, chat_type="private", chat_id=None):
    return {"callback_query": {
        "id": "callback-id",
        "message": {
            "chat": {"id": user if chat_id is None else chat_id, "type": chat_type},
            "message_id": 17,
        },
        "from": {"id": user, "is_bot": False},
        "data": action,
    }}


def test_telegram_admin_ids_are_a_strict_allowlist(monkeypatch):
    monkeypatch.setenv(ADMIN_ENV, '[1234,4321,1234]')
    assert TelegramSettings(_secrets_dir=None).telegram_admin_user_ids == {ADMIN, GUEST}
    monkeypatch.setenv(ADMIN_ENV, '["1234"]')
    with pytest.raises(ValidationError):
        TelegramSettings(_secrets_dir=None)
    monkeypatch.delenv(ADMIN_ENV)
    assert not TelegramSettings(_secrets_dir=None).telegram_admin_user_ids


async def test_untrusted_updates_cannot_read_or_change_moderation():
    settings = TelegramSettings(telegram_admin_user_ids={ADMIN}, _secrets_dir=None)
    for action in ("autoban:off", "interval:30", "stats", "decision:bans:1"):
        for unauthorized in (
            callback(action, GUEST),
            callback(action, ADMIN, chat_type="supergroup", chat_id=-10),
            callback(action, ADMIN, chat_id=GUEST),
        ):
            reply = await route_update(None, unauthorized, "rustbot", settings)
            assert reply.alert == RESTRICTED and reply.view is None
    reply = await route_update(None, message("/menu", GUEST), "rustbot", settings)
    assert reply.view.text == RESTRICTED and reply.view.keyboard is None
    group = message("/menu", chat_type="group")
    assert await route_update(None, group, "rustbot", settings) is None
    assert await route_update(None, message("/menu@another_bot"), "rustbot", settings) is None
    reply = await route_update(None, message("/id", GUEST), "rustbot", settings)
    assert reply.view.text == f"Ваш Telegram ID: {GUEST}"
    reply = await route_update(None, callback("interval:31"), "rustbot", settings)
    assert reply.view is None and "устарела" in reply.alert
    disabled = TelegramSettings(telegram_admin_user_ids=set(), _secrets_dir=None)
    assert (await route_update(None, callback("autoban:off"), "rustbot", disabled)).view is None


def callbacks(payload):
    return [button["callback_data"] for row in payload["reply_markup"]["inline_keyboard"]
            for button in row if "callback_data" in button]


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_menu_handles_commands_and_callbacks_against_postgresql(monkeypatch):
    project = uuid4().int % (2**29) + 1
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    settings = TelegramSettings(
        rustapp_project_id=project, telegram_admin_user_ids={ADMIN}, _secrets_dir=None
    )
    now = datetime(2035, 3, 15, 12, 5, 10, tzinfo=UTC)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is UTC
            return now

    monkeypatch.setattr(telegram_menu, "datetime", FixedClock)
    at = int(now.timestamp() * 1000)

    def make_decision(project, state, position):
        return Decision(
            project_id=project, server_id=163, steam_id="76561198000000321",
            state=state, external_id=887 if state == "confirmed" else None,
            action="ban", primary_pattern="P04", connected_at=at + position,
            matches={"P04": {"at": at, "settings": Patterns().P04.model_dump(),
                             "evidence": {"prior_bans": [77]}}},
            reference_ban_id=77, verdict="confirmed_cheating", verdict_note="Проверено вручную",
            eligibility={"outcome": "eligible", "project_ms": 1000},
        )

    try:
        async with sessions.begin() as db:
            issued = make_decision(project, "confirmed", 0)
            pending = make_decision(project, "pending", 1)
            other = make_decision(project + 1, "confirmed", 2)
            db.add_all([issued, pending, other])
            for seconds in (1, 30, 61, 1800, 4000, 86_500):
                db.add(RustAppRequest(requested_at=now - timedelta(seconds=seconds)))
            await db.flush()
            issued_id, pending_id, other_id = issued.id, pending.id, other.id
        updates = iter(enumerate([
            message("/menu"),
            callback("autoban:off"),
            callback("autoban:off"),
            callback("autoban:on"),
            callback("interval"),
            callback("interval:60"),
            callback("stats"),
            callback("decisions"),
            callback("bans"),
            callback(f"decision:bans:{issued_id}"),
            callback(f"decision:decisions:{other_id}"),
            callback("autoban:off", GUEST),
        ], start=80))
        next_offset = None
        replies = []
        answers = []

        async def telegram(request):
            nonlocal next_offset
            method = request.url.path.rsplit("/", 1)[-1]
            payload = json.loads(request.content)
            if method == "getMe":
                result = {"username": "RustBot"}
            elif method == "getUpdates":
                assert payload.get("offset") == next_offset
                assert "callback_query" in payload["allowed_updates"]
                item = next(updates, None)
                if item is None:
                    raise asyncio.CancelledError
                update_id, update = item
                next_offset = update_id + 1
                result = [{**update, "update_id": update_id}]
            elif method == "answerCallbackQuery":
                answers.append(payload)
                result = True
            else:
                assert method in {"sendMessage", "editMessageText"}
                assert payload["chat_id"] == ADMIN
                if method == "editMessageText":
                    assert payload["message_id"] == 17
                assert "parse_mode" not in payload
                replies.append(payload)
                result = {"message_id": 17}
            return httpx2.Response(200, json={"ok": True, "result": result})

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(telegram)) as http:
            with pytest.raises(asyncio.CancelledError):
                async with asyncio.timeout(5):
                    await listen(sessions, http, SecretStr("test"), settings)

        assert len(replies) == 11 and len(answers) == 11
        assert "autoban:off" in callbacks(replies[0])
        assert "autoban:on" in callbacks(replies[1])
        assert "autoban:on" in callbacks(replies[2])
        assert "autoban:off" in callbacks(replies[3])
        expected_intervals = {f"interval:{seconds}" for seconds in (30, 60, 90, 120, 150)}
        assert set(callbacks(replies[4])) == expected_intervals | {"menu"}
        assert "Текущий интервал: 60 с." in replies[5]["text"]
        assert "За 1 минуту: 2\nЗа 15 минут: 3\nЗа час: 4\nЗа сутки: 5" in replies[6]["text"]
        assert callbacks(replies[7])[:2] == [f"decision:decisions:{pending_id}",
                                             f"decision:decisions:{issued_id}"]
        assert callbacks(replies[8]) == [f"decision:bans:{issued_id}", "bans", "menu"]
        detail = replies[9]["text"]
        for text in ["Бан RustApp: №887", "Исходный бан: №77", "Проверено вручную", "03.2035"]:
            assert text in detail
        assert "ban-view-id=887" in replies[9]["reply_markup"]["inline_keyboard"][0][0]["url"]
        assert replies[10]["text"] == "Решение не найдено."
        assert answers[-1]["show_alert"] and answers[-1]["text"] == RESTRICTED
        async with sessions() as db:
            assert await autoban_enabled(db, project)
            assert await autoban_enabled(db, project + 1)
            assert await player_poll_seconds(db, project) == 60
            assert await player_poll_seconds(db, project + 1) == 150
    finally:
        await engine.dispose()
