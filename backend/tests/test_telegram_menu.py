import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import TelegramSettings
from app.crud.moderation_control import autoban_enabled, player_poll_seconds
from app.crud.projects import save_daily_player_count
from app.models import Decision, RustAppRequest
from app.services.moderation import telegram_menu
from app.services.moderation.facts import Patterns
from app.services.moderation.telegram_menu import PRIVATE_CHAT_ONLY, route_update
from app.workers.notify_telegram import listen

USER = 1234
ANOTHER_USER = 4321


def message(text, user=USER, *, chat_type="private", chat_id=None):
    return {"message": {
        "chat": {"id": user if chat_id is None else chat_id, "type": chat_type},
        "from": {"id": user, "is_bot": False},
        "text": text,
    }}


def callback(action, user=USER, *, chat_type="private", chat_id=None):
    return {"callback_query": {
        "id": "callback-id",
        "message": {
            "chat": {"id": user if chat_id is None else chat_id, "type": chat_type},
            "message_id": 17,
        },
        "from": {"id": user, "is_bot": False},
        "data": action,
    }}


async def test_menu_rejects_group_and_mismatched_callback_chats():
    settings = TelegramSettings(_secrets_dir=None)
    for action in ("autoban:off", "interval:30", "stats", "growth:7", "decision:bans:1"):
        for unauthorized in (
            callback(action, USER, chat_type="supergroup", chat_id=-10),
            callback(action, USER, chat_id=ANOTHER_USER),
        ):
            reply = await route_update(None, unauthorized, "rustbot", settings)
            assert reply.alert == PRIVATE_CHAT_ONLY and reply.view is None
    group = message("/menu", chat_type="group")
    assert await route_update(None, group, "rustbot", settings) is None
    assert await route_update(None, message("/menu@another_bot"), "rustbot", settings) is None
    reply = await route_update(None, callback("interval:31"), "rustbot", settings)
    assert reply.view is None and "устарела" in reply.alert


def callbacks(payload):
    return [button["callback_data"] for row in payload["reply_markup"]["inline_keyboard"]
            for button in row if "callback_data" in button]


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_menu_handles_commands_and_callbacks_against_postgresql(monkeypatch, authorize):
    project = uuid4().int % (2**29) + 1
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    settings = TelegramSettings(rustapp_project_id=project, _secrets_dir=None)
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

    request_ids = []
    try:
        async with sessions.begin() as db:
            await authorize(db, project, USER)
            await authorize(db, project, ANOTHER_USER)
            issued = make_decision(project, "confirmed", 0)
            pending = make_decision(project, "pending", 1)
            other = make_decision(project + 1, "confirmed", 2)
            db.add_all([issued, pending, other])
            samples = [
                RustAppRequest(requested_at=now - timedelta(seconds=seconds))
                for seconds in (1, 30, 61, 1800, 4000, 86_500)
            ]
            db.add_all(samples)
            await db.flush()
            request_ids = [sample.id for sample in samples]
            issued_id, pending_id, other_id = issued.id, pending.id, other.id
        updates = iter(enumerate([
            message("/menu"),
            callback("autoban:off"),
            callback("autoban:off"),
            callback("autoban:on"),
            callback("interval"),
            callback("interval:10"),
            callback("stats"),
            callback("decisions"),
            callback("bans"),
            callback(f"decision:bans:{issued_id}"),
            callback(f"decision:decisions:{other_id}"),
            message("/menu", ANOTHER_USER),
            callback("autoban:off", ANOTHER_USER),
            callback("autoban:on", USER, chat_type="group", chat_id=-50),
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
                assert payload["chat_id"] in {USER, ANOTHER_USER}
                if method == "editMessageText":
                    assert payload["message_id"] == 17
                assert payload["parse_mode"] == "HTML"
                replies.append(payload)
                result = {"message_id": 17}
            return httpx2.Response(200, json={"ok": True, "result": result})

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(telegram)) as http:
            with pytest.raises(asyncio.CancelledError):
                async with asyncio.timeout(5):
                    await listen(sessions, http, SecretStr("test"), settings)

        assert len(replies) == 13 and len(answers) == 12
        assert "autoban:off" in callbacks(replies[0])
        assert "growth:7" in callbacks(replies[0])
        assert "autoban:on" in callbacks(replies[1])
        assert "autoban:on" in callbacks(replies[2])
        assert "autoban:off" in callbacks(replies[3])
        expected_intervals = {f"interval:{seconds}" for seconds in (10, 30, 60, 90, 120, 150)}
        assert set(callbacks(replies[4])) == expected_intervals | {"menu"}
        assert "Текущий интервал: 10 с." in replies[5]["text"]
        assert "rights" in callbacks(replies[0]) and "Ваши права:" not in replies[0]["text"]
        stats = replies[6]["text"]
        assert "<pre>" in stats and "МСК" in stats
        rows = stats.split("<pre>")[1].split("</pre>")[0].splitlines()
        assert [line.split() for line in rows] == [
            ["1", "мин", "2"], ["15", "мин", "3"], ["1", "час", "4"], ["24", "часа", "5"]
        ]
        assert callbacks(replies[7])[:2] == [f"decision:decisions:{pending_id}",
                                             f"decision:decisions:{issued_id}"]
        assert callbacks(replies[8]) == [f"decision:bans:{issued_id}", "bans", "menu"]
        detail = replies[9]["text"]
        for text in ["Бан RustApp: №887", "Исходный бан: №77", "Чит подтверждён", "03.2035"]:
            assert text in detail
        assert "Проверено вручную" not in detail
        assert "ban-view-id=887" in replies[9]["reply_markup"]["inline_keyboard"][0][0]["url"]
        assert replies[10]["text"] == "Решение не найдено."
        assert "autoban:off" in callbacks(replies[11]) and replies[11]["chat_id"] == ANOTHER_USER
        assert "autoban:on" in callbacks(replies[12]) and replies[12]["chat_id"] == ANOTHER_USER
        assert answers[-1]["show_alert"] and answers[-1]["text"] == PRIVATE_CHAT_ONLY
        async with sessions() as db:
            assert not await autoban_enabled(db, project)
            assert await autoban_enabled(db, project + 1)
            assert await player_poll_seconds(db, project) == 10
            assert await player_poll_seconds(db, project + 1) == 150
    finally:
        # Request statistics are installation-wide, unlike the project-scoped fixtures.
        async with sessions.begin() as db:
            await db.execute(delete(RustAppRequest).where(RustAppRequest.id.in_(request_ids)))
        await engine.dispose()


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_growth_menu_uses_shared_daily_counts_and_marks_missing_days(monkeypatch, authorize):
    project = uuid4().int % (2**29) + 1
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    settings = TelegramSettings(rustapp_project_id=project, _secrets_dir=None)
    now = datetime(2035, 3, 15, 12, tzinfo=UTC)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is UTC
            return now

    monkeypatch.setattr(telegram_menu, "datetime", FixedClock)
    try:
        async with sessions.begin() as db:
            await authorize(db, project, USER, ["stats"])
            await authorize(db, project + 1, USER, ["stats"])
            for day, size in ((1, 1020), (2, 1000), (4, 990), (5, 990), (8, 977), (9, 970)):
                sample = now - timedelta(days=day) + timedelta(hours=8)
                await save_daily_player_count(db, project, sample, size)
            await save_daily_player_count(db, project + 1, now - timedelta(hours=16), 9000)
        async with sessions() as db:
            weekly = await route_update(db, callback("growth:7"), "rustbot", settings)
            monthly = await route_update(db, callback("growth:30"), "rustbot", settings)
            other = TelegramSettings(rustapp_project_id=project + 1, _secrets_dir=None)
            incomplete = await route_update(db, callback("growth:7"), "rustbot", other)
        assert "08.03–14.03 · МСК" in weekly.view.text
        assert "Прирост: <b>+20</b>" in weekly.view.text
        assert "Дней с данными: 2 из 7" in weekly.view.text
        assert "В базе на 14.03: 1 020" in weekly.view.text
        rows = weekly.view.text.split("<pre>")[1].split("</pre>")[0].splitlines()
        assert len(rows) == 7 and max(map(len, rows)) <= 25
        assert rows[0].split() == ["14.03", "▰" * 7, "+20"]
        assert rows[1].split() == ["13.03", "—"] and "нет данных" in weekly.view.text
        assert rows[3].split() == ["11.03", "0"]
        assert weekly.view.keyboard[0][0]["text"] == "✓ 7 дней"
        assert "Прирост: <b>+27</b>" in monthly.view.text
        assert "Дней с данными: 3 из 30" in monthly.view.text
        assert monthly.view.keyboard[0][1]["text"] == "✓ 30 дней"
        assert "Для расчёта нужны два соседних дневных снимка" in incomplete.view.text
        assert "В базе на 14.03: 9 000" in incomplete.view.text
    finally:
        await engine.dispose()
