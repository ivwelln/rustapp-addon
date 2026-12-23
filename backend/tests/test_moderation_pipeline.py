"""PostgreSQL integration test. The URL must point to a migrated, dedicated test database."""

import json
import logging
import os
from uuid import uuid4

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.clients.rustapp.client import RustAppClient, create_rustapp_http_client
from app.clients.rustapp.exceptions import RustAppRequestNotSent, RustAppTimeoutError
from app.clients.telegram import TelegramError
from app.core.config import ModerationSettings, Settings
from app.crud.moderation import archive, enqueue, enqueue_report, now_ms
from app.crud.moderation_control import set_autoban, set_p01_tolerance
from app.crud.player_data import save_response
from app.crud.presence import confirm_presence_connection, save_presence
from app.models import (
    CollectionJob,
    CombatKill,
    Decision,
    Observation,
    Player,
    PlayerData,
    PlayerPlaytime,
    PlayerSession,
    ReferenceBan,
    TelegramBanNotification,
    TelegramSubscription,
)
from app.services.moderation.afk_profile import (
    AFK_PROFILE_DELAY_MS,
    AFK_PROFILE_RETRY_MS,
    claim_afk_profile,
    load_afk_profile,
)
from app.services.moderation.bans import covers_requested_ban, deliver, reconcile, sync_bans
from app.services.moderation.collect import collect
from app.services.moderation.facts import Patterns
from app.services.moderation.notifications import send_next_notification
from app.services.moderation.subscriptions import handle_subscription, unsubscribe


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_unknown_afk_player_gets_only_targeted_profile_and_bounded_retry():
    project = uuid4().int % (2**30) + 1
    player = "76561198000000001"
    known = "76561198000000002"
    now = now_ms()
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    requests = []

    def details(request):
        assert request.url.path == f"/players/{player}/details"
        assert request.extensions["afk_profile_since"] == now
        requests.append(request)
        if len(requests) == 1:
            return httpx2.Response(404)
        return httpx2.Response(
            200,
            json={
                "player": {
                    "project_id": project,
                    "steam_id": player,
                    "server_id": 163,
                    "status": "afk",
                    "created_at": now,
                    "steam_name": "Профиль загружен",
                    "last_no_license": True,
                }
            },
        )

    try:
        async with sessions.begin() as db:
            await save_presence(db, project, {player: "afk", known: "afk"}, now * 1_000_000)
            await save_response(db, project, known, "browse-full", now, {"steam_name": "Старый"})
            assert await claim_afk_profile(db, project, now) is None
        settings = Settings(rustapp_access_token="test", rustapp_project_id=project)
        async with create_rustapp_http_client(
            settings, transport=httpx2.MockTransport(details)
        ) as http:
            client = RustAppClient(http)
            first_at = now + AFK_PROFILE_DELAY_MS
            async with sessions.begin() as db:
                job = await claim_afk_profile(db, project, first_at)
                assert job.steam_id == player and job.attempts == 1
            async with sessions.begin() as db:
                await load_afk_profile(db, client, project, job)
                assert (
                    await claim_afk_profile(db, project, first_at + AFK_PROFILE_RETRY_MS - 1)
                    is None
                )
                job = await claim_afk_profile(db, project, first_at + AFK_PROFILE_RETRY_MS)
                assert job.steam_id == player and job.attempts == 2
            async with sessions.begin() as db:
                await load_afk_profile(db, client, project, job)
                profile = await db.get(PlayerData, (project, player))
                assert (
                    profile.responses["details"]["payload"]["player"]["steam_name"]
                    == "Профиль загружен"
                )
                assert (
                    await claim_afk_profile(db, project, first_at + 2 * AFK_PROFILE_RETRY_MS)
                    is None
                )
                assert await db.get(CollectionJob, (project, player)) is None
        assert len(requests) == 2
    finally:
        await engine.dispose()


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
@pytest.mark.parametrize(
    "outcome",
    [
        "confirmed",
        "confirmed_after_exit",
        "confirmed_without_telegram",
        "empty_combat_steam_id",
        "wrong_ip",
        "missing_ip",
        "already_banned",
        "observe",
        "pause_before_send",
        "new_session",
        "other_server",
        "became_licensed",
        "unknown_license",
        "three_hours",
        "protected_on_join",
        "live_only",
        "combined_three_hours",
        "missing_live_hours",
        "different_timer_session",
        "protected_on_recheck",
        "long_playtime",
        "incomplete_year",
        "stats_error",
        "local_counter_failure",
        "has_teammate",
        "unknown_team",
        "kd_tied",
        "p09_kd_losing",
        "p09_melee_tools",
        "incomplete_combat",
        "combat_outside_window",
        "combat_missing_evidence",
        "late_cheat_report",
        "late_p11_report",
        "p11_kd_tied",
        "p01_narrowed_during_preflight",
        "p04_no_kd",
        "p04_after_combat_kd_blocker",
        "p13_whitelisted_victim",
        "p17_bow",
        "p18_returning",
        "p18_date_missing",
    ],
)
async def test_join_archive_decide_and_reconcile_timeout(outcome, caplog):
    caplog.set_level(logging.INFO, logger="app")
    session_ip = None if outcome == "missing_ip" else "192.0.2.1"
    project = uuid4().int % (2**30) + 1
    group_id = -(10**12 + project)
    private_id, blocked_id, stopped_id = (project * 4 + i for i in (1, 2, 3))
    chat_ids = (group_id, private_id, blocked_id, stopped_id)

    def command(chat_id, text):
        return {
            "message": {
                "chat": {
                    "id": chat_id,
                    "type": "supergroup" if chat_id < 0 else "private",
                },
                "text": text,
            }
        }

    sid = "76561198000000000"
    now = now_ms()
    start = now - (10_801_000 if outcome == "live_only" else 100_000)
    profile = dict(
        project_id=project,
        steam_id=sid,
        server_id=163,
        status="online",
        steam_name="Игрок <&>",
        last_no_license=True,
        ip=session_ip,
        created_at=start,
        team=[sid],
    )
    requests = []
    feed = [
        dict(
            id=event_number,
            created_at=start + 1000 + event_number,
            server_id=163,
            project_id=project,
            initiator={"steam_id": sid},
            target={"steam_id": str(int(sid) + event_number)},
            distance=51,
            kill_bone="head",
            weapon="rifle.ak",
        )
        for event_number in range(1, 5 if outcome in {"p09_kd_losing", "p09_melee_tools"} else 4)
    ]
    if outcome.startswith("p18_"):
        profile.update(created_at=start - 86_400_000, steam_data={"signed_at": 1549832399000})
        feed = []
    if outcome == "p17_bow":
        feed = [{**feed[0], "weapon": "bow.hunting", "distance": 50.1, "kill_bone": "chest"}]
    if outcome == "p09_melee_tools":
        for i, item in enumerate(feed):
            item["weapon"] = "stone.pickaxe" if i == 0 else "hatchet"
    if outcome == "p13_whitelisted_victim":
        profile.update(
            steam={"profile_private": True},
            steam_data={"visible": False, "signed_at": None},
            ip_details={"provider": "PJSC Rostelecom", "country_code": "RU", "city": "Tambov"},
        )
        feed = feed[:1]
    p11 = outcome in {"late_p11_report", "p11_kd_tied"}
    p01 = outcome == "p01_narrowed_during_preflight"
    if p01:
        profile["steam_data"] = {"signed_at": start - 500_000_000}
        feed = []
    p04 = outcome in {"p04_no_kd", "p04_after_combat_kd_blocker"}
    if p11:
        feed = feed[:2]
    if p04:
        profile.update(
            steam={"profile_private": True}, steam_data={"visible": False, "signed_at": None}
        )
    if outcome == "late_cheat_report":
        for event_number in (4, 5):
            feed.append(
                {
                    **feed[-1],
                    "id": event_number,
                    "target": {"steam_id": str(int(sid) + event_number)},
                }
            )
        for kill in feed:
            kill["hit_history"] = [
                {
                    "time": time,
                    "attacker_steam_id": sid,
                    "target_steam_id": kill["target"]["steam_id"],
                    "bone": "head",
                    "hp_old": 100 - 50 * time,
                    "hp_new": 50 - 50 * time,
                }
                for time in (0, 1)
            ]
        feed.sort(key=lambda kill: kill["created_at"], reverse=True)
    submitted = []
    timer_restored = False
    before_delivery = False
    bans = [
        dict(
            id=788,
            created_at=start,
            project_id=project,
            steam_id=sid,
            computed_is_active=True,
            reason="тест",
            server_ids=[] if outcome == "already_banned" else [163],
            ban_ip_active=True,
            ban_ip="192.0.2.1",
        )
    ]

    reference_ban = dict(
        id=787,
        created_at=start - 1000,
        project_id=project,
        steam_id=str(int(sid) + 10),
        computed_is_active=True,
        reason="Чит",
        server_ids=[163],
    )

    def handle(req):
        path = req.url.path
        assert not path.endswith("/session-history")
        requests.append(path)
        if req.method == "PUT":
            assert path == f"/players/{sid}/ban"
            payload = json.loads(req.content)
            assert set(payload) == {"bans", "override_broadcast"}
            assert payload["override_broadcast"] is True
            (body,) = payload["bans"]
            assert "override_broadcast" not in body
            submitted.append(body)
            bans.append(
                {
                    **body,
                    "ban_ip": "192.0.2.2" if outcome == "wrong_ip" else body["ban_ip"],
                    "project_id": project,
                    "id": 789,
                    "created_at": now,
                    "computed_is_active": True,
                }
            )
            raise httpx2.ReadTimeout("Response lost", request=req)
        if path.endswith("/details"):
            if before_delivery and outcome == "has_teammate":
                profile["team"] = [str(int(sid) + 10)]
            if before_delivery and outcome == "unknown_team":
                profile.pop("team", None)
            data = {"player": profile}
            seconds = {"live_only": 10_800, "combined_three_hours": 100}.get(outcome, 0)
            data["entity"] = {
                "connected_at": start,
                "server_id": profile["server_id"],
                "seconds_connected": seconds if before_delivery or outcome == "live_only" else 0,
            }
            if before_delivery and outcome == "missing_live_hours" and not timer_restored:
                del data["entity"]["seconds_connected"]
        elif path.endswith("/checks"):
            data = {"total": 5, "results": [{"private": "omit"}]}
        elif path.endswith("/stats"):
            start_at = int(req.url.params["time_from"])
            end_at = int(req.url.params["time_to"])
            assert end_at == start - 1
            day_ms = 86_400_000
            buckets = {
                str(day): {"date": day, "hours_played": 0}
                for day in range(start_at // day_ms * day_ms, end_at + 1, day_ms)
            }
            hours = (
                {"three_hours": 3, "long_playtime": 21.67, "combined_three_hours": 2.98}.get(
                    outcome, 0
                )
                if before_delivery
                else 0
            )
            if outcome == "protected_on_join":
                hours = 21.67
            if outcome == "protected_on_recheck":
                hours = 3 if before_delivery else 2.5
            buckets[max(buckets)]["hours_played"] = hours
            if before_delivery and outcome == "incomplete_year":
                buckets.pop(min(buckets))
            if before_delivery and outcome == "stats_error":
                return httpx2.Response(503)
            owner = "" if outcome == "empty_combat_steam_id" else sid
            data = {"kills": {"steam_id": owner}, "playTime": {"total": hours, "stats": buckets}}
        elif path == "/ban/browse" and req.url.params.get("ban_ids[]") == "787":
            data = {"page": 0, "results": [reference_ban]}
        elif path.endswith("/kill-feed") and before_delivery:
            assert outcome != "p04_no_kd"
            page = int(req.url.params["page"])
            lower, upper = (int(req.url.params[key]) for key in ("time_from", "time_to"))
            if p11:
                assert (lower, upper) == (start, now - 500)
            else:
                assert lower <= upper == max(kill["created_at"] for kill in feed)
            events = sorted(
                (kill for kill in feed if lower <= kill["created_at"] <= upper),
                key=lambda kill: kill["created_at"],
                reverse=True,
            )
            if outcome in {
                "kd_tied", "p09_kd_losing", "p11_kd_tied", "p04_after_combat_kd_blocker"
            }:
                deaths = len(events) + (outcome == "p09_kd_losing")
                events.extend(
                    {
                        **feed[0],
                        "id": event_id + 100,
                        "initiator": feed[0]["target"],
                        "target": feed[0]["initiator"],
                    }
                    for event_id in range(deaths)
                )
            if outcome == "combat_outside_window":
                events.extend(
                    {
                        **feed[0],
                        "id": 100 + i,
                        "created_at": at,
                        "initiator": feed[0]["target"],
                        "target": feed[0]["initiator"],
                    }
                    for i, at in enumerate((lower - 1, upper + 1, upper + 2, upper + 3))
                )
            if outcome == "combat_missing_evidence":
                events.pop()
            events.sort(key=lambda kill: kill["created_at"], reverse=True)
            limit = 3 if outcome in {"p09_kd_losing", "combat_outside_window"} else 25
            data = {
                "page": page,
                "limit": limit,
                "results": events[page * limit : (page + 1) * limit],
            }
            if outcome == "incomplete_combat":
                data["total"] = len(events) + 1
        else:
            records = {
                "kill-feed": feed,
                "reports": [],
                "ip-history": [],
                "browse": bans,
            }
            data = {"page": 0, "results": records[path.split("/")[-1]]}
        return httpx2.Response(200, json=data)

    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    config = Settings(rustapp_access_token="test", rustapp_project_id=project)
    settings = ModerationSettings()
    enabled_patterns = {
        "late_cheat_report": {"P06", "P07"},
        "late_p11_report": {"P11"},
        "p11_kd_tied": {"P11"},
        "p04_no_kd": {"P04"},
        "p04_after_combat_kd_blocker": {"P04", "P05"},
        "p13_whitelisted_victim": {"P13"},
        "p09_kd_losing": {"P09"},
    }.get(outcome)
    if enabled_patterns:
        settings = ModerationSettings(
            patterns=Patterns.model_validate(
                {
                    code: {"action": "off"}
                    for code in Patterns.model_fields
                    if code not in enabled_patterns
                }
            )
        )
    try:
        async with create_rustapp_http_client(
            config, transport=httpx2.MockTransport(handle)
        ) as http:
            client = RustAppClient(http)
            async with sessions.begin() as db:
                if outcome == "observe":
                    await set_autoban(db, project, False)
                await confirm_presence_connection(db, project, now)
                await save_presence(db, project, {sid: "joining"}, (start - 25) * 1_000_000)
                await save_presence(
                    db,
                    project,
                    {sid: "online"},
                    start * 1_000_000,
                    server_info={sid: (163, True)},
                )
                await enqueue(db, project, [sid, sid], seed=False)
                if p01:
                    await set_p01_tolerance(db, project, 259200)
                if p04 or p01:
                    db.add(
                        ReferenceBan(
                            project_id=project,
                            ban_id=reference_ban["id"],
                            steam_id=reference_ban["steam_id"],
                            at=reference_ban["created_at"],
                            signed_at=start - 600_000_000 if p01 else None,
                            server_id=163,
                            pirated=True,
                            eligible=True,
                            payload=reference_ban,
                        )
                    )
                if outcome == "p13_whitelisted_victim":
                    victim = feed[0]["target"]["steam_id"]
                    db.add(Player(project_id=project, steam_id=victim, is_whitelisted=True))
                    await save_presence(
                        db,
                        project,
                        {victim: "online"},
                        (start - 1000) * 1_000_000,
                        server_info={victim: (163, False)},
                    )
            for _ in range(2):
                async with sessions.begin() as db:
                    job = await db.get(CollectionJob, (project, sid), with_for_update=True)
                    await collect(db, client, job, settings)
            if p01:
                query = select(Decision).where(Decision.project_id == project)
                async with sessions() as db:
                    decision = await db.scalar(query)
                    assert decision.primary_pattern == "P02" and decision.state == "pending"
                    assert decision.matches["P01"]["settings"]["tolerance_seconds"] == 259200

                async def narrow_during_stats(request):
                    if request.url.path.endswith("/stats"):
                        async with sessions.begin() as db:
                            await set_p01_tolerance(db, project, 60)

                http.event_hooks["request"].append(narrow_during_stats)
                before_delivery = True
                await deliver(sessions, client, project, settings)
                async with sessions() as db:
                    assert (await db.scalar(query)).state == "pending"
                await deliver(sessions, client, project, settings)
                async with sessions() as db:
                    assert (await db.scalar(query)).state == "recorded"
                assert not submitted
                return
            if outcome.startswith("p18_"):
                before_delivery = True
                requests.clear()
                query = select(Decision).where(Decision.project_id == project)
                async with sessions.begin() as db:
                    row = await db.scalar(query)
                    assert row.primary_pattern == "P18" and row.state == "pending"
                    if outcome == "p18_date_missing":
                        profile["steam_data"] = {}
                        cache = await db.get(PlayerPlaytime, (project, sid))
                        cache.live_checked_at = now - 11_000
                if outcome == "p18_date_missing":
                    await deliver(sessions, client, project, settings)
                    async with sessions() as db:
                        row = await db.scalar(query)
                        assert row.state == "cancelled"
                        assert row.eligibility["outcome"] == "profile_changed"
                    assert not submitted
                    return
                with pytest.raises(RustAppTimeoutError):
                    await deliver(sessions, client, project, settings)
                assert f"/players/{sid}/kill-feed" not in requests
                assert len(submitted) == 1 and submitted[0]["reason"] == "Чит"
                comment = submitted[0]["comment"]
                assert ":P18 | Признак авторега" in comment
                assert "10.02.2019 23:59:59 МСК" in comment and "06–10.02.2019" in comment
                async with sessions.begin() as db:
                    await reconcile(db, client, project, 163)
                    await sync_bans(db, client, project)
                    assert (await db.scalar(query)).state == "confirmed"
                    assert not (await db.get(ReferenceBan, (project, 789))).eligible
                return
            if outcome == "p17_bow":
                before_delivery = True
                requests.clear()
                with pytest.raises(RustAppTimeoutError):
                    await deliver(sessions, client, project, settings)
                assert f"/players/{sid}/kill-feed" in requests
                assert len(submitted) == 1 and ":P17 |" in submitted[0]["comment"]
                assert "50.1 м" in submitted[0]["comment"]
                return
            if outcome == "p09_melee_tools":
                await deliver(sessions, client, project, settings)
                async with sessions() as db:
                    assert await db.scalar(
                        select(Decision.id).where(Decision.project_id == project)
                    ) is None
                    assert await db.scalar(
                        select(func.count()).select_from(CombatKill)
                        .where(CombatKill.project_id == project)
                    ) == 4
                assert not submitted
                return
            if outcome == "p13_whitelisted_victim":
                async with sessions() as db:
                    decision = await db.scalar(
                        select(Decision).where(Decision.project_id == project)
                    )
                    assert decision.state == "pending"
                    assert decision.matches["P13"]["evidence"]["variant"] == "whitelisted_victim"
                return
            if p04:
                async with sessions() as db:
                    decision = await db.scalar(
                        select(Decision).where(Decision.project_id == project)
                    )
                    assert set(decision.matches) == enabled_patterns
                before_delivery = True
                requests.clear()
                with pytest.raises(RustAppTimeoutError):
                    await deliver(sessions, client, project, settings)
                assert len(submitted) == 1
                assert ":P04 |" in submitted[0]["comment"]
                assert (f"/players/{sid}/kill-feed" in requests) == (
                    outcome == "p04_after_combat_kd_blocker"
                )
                return
            if outcome == "late_cheat_report" or p11:
                async with sessions.begin() as db:
                    decision_query = select(Decision).where(Decision.project_id == project)
                    assert await db.scalar(decision_query) is None
                    count = 2 if p11 else 1
                    for report_id, kill in enumerate(feed[:count], 1):
                        report = {
                            "id": report_id,
                            "created_at": now - 500,
                            "reason": "cHeAt",
                            "server_id": 163,
                            "target_steam_id": sid,
                            "initiator_steam_id": kill["target"]["steam_id"],
                        }
                        assert await enqueue_report(db, project, sid, report)
                    job = await db.get(CollectionJob, (project, sid), with_for_update=True)
                    await collect(db, client, job, settings)
                    decision = await db.scalar(decision_query)
                    assert decision.state == "pending"
                    assert set(decision.matches) == enabled_patterns
                    assert (
                        decision.matches[decision.primary_pattern]["evidence"]["reports"][0]["id"]
                        == 1
                    )
                    assert requests.count(f"/players/{sid}/reports") == 1
                if p11:
                    before_delivery = True
                    requests.clear()
                    if outcome == "p11_kd_tied":
                        await deliver(sessions, client, project, settings)
                        async with sessions() as db:
                            decision = await db.scalar(decision_query)
                            assert decision.state == "cancelled"
                            assert decision.eligibility["outcome"] == "non_positive_kd"
                            assert decision.eligibility["combat_kills"] == 2
                            assert decision.eligibility["combat_deaths"] == 2
                        assert not submitted
                    else:
                        with pytest.raises(RustAppTimeoutError):
                            await deliver(sessions, client, project, settings)
                        assert len(submitted) == 1
                        assert ":P11 |" in submitted[0]["comment"]
                    assert f"/players/{sid}/kill-feed" in requests
                return
            if outcome in {"protected_on_join", "live_only"}:
                async with sessions() as db:
                    assert (await db.get(Player, (project, sid))).is_whitelisted
                    assert not await db.scalar(
                        select(Decision.id).where(Decision.project_id == project)
                    )
                    job = await db.get(CollectionJob, (project, sid))
                    assert job.due_at is None
                assert f"/players/{sid}/kill-feed" not in requests
                if outcome == "live_only":
                    assert requests == [f"/players/{sid}/details"]
                assert not submitted
                return
            if outcome == "protected_on_recheck":
                assert requests.count(f"/players/{sid}/stats") == 1
                async with sessions.begin() as db:
                    job = await db.get(CollectionJob, (project, sid))
                    cache = await db.get(PlayerPlaytime, (project, sid))
                    assert cache.annual_ms == 9_000_000
                    assert job.playtime_due_at == cache.annual_checked_at + 1_800_000
                    before_delivery = True
                    requests.clear()
                    job.playtime_due_at = now_ms() - 1
                    await collect(db, client, job, settings)
                    await db.refresh(cache)
                    assert cache.annual_ms == 10_800_000
                    assert (await db.get(Player, (project, sid))).is_whitelisted
                    assert job.due_at is None
                    assert requests == [f"/players/{sid}/details", f"/players/{sid}/stats"]
                return
            async with sessions.begin() as db:
                row = (
                    await db.scalars(select(Decision).where(Decision.project_id == project))
                ).one()
                pattern = "P09" if outcome == "p09_kd_losing" else "P05"
                assert row.primary_pattern == pattern
                assert row.state == ("recorded" if outcome == "observe" else "pending")
                assert set(row.matches) == {pattern}
                assert await db.scalar(
                    select(func.count())
                    .select_from(CombatKill)
                    .where(CombatKill.project_id == project)
                ) == len(feed)
                observations = (
                    await db.scalars(select(Observation).where(Observation.project_id == project))
                ).all()
                assert len(observations) == 6
                assert requests.count(f"/players/{sid}/details") == 2
                assert next(
                    observation.payload
                    for observation in observations
                    if observation.source == "checks"
                ) == {"total": 5}
                cache = await db.get(PlayerPlaytime, (project, sid))
                if outcome == "different_timer_session":
                    cache.live_session_key -= 1
                if outcome in {
                    "other_server", "became_licensed", "unknown_license", "combined_three_hours",
                    "has_teammate", "unknown_team", "missing_live_hours",
                }:
                    # The player changes after the last confirmed profile expires.
                    data = await db.get(PlayerData, (project, sid))
                    cache.live_checked_at = now - 11_000
                    await save_response(
                        db, project, sid, "details", cache.live_checked_at,
                        data.responses["details"]["payload"],
                    )
            before_delivery = True
            if outcome == "missing_live_hours":
                requests.clear()
                await deliver(sessions, client, project, settings)
                await deliver(sessions, client, project, settings)
                assert requests == [f"/players/{sid}/details"] and not submitted
                async with sessions.begin() as db:
                    row = await db.scalar(select(Decision).where(Decision.project_id == project))
                    assert row.state == "pending"
                    check = row.eligibility
                    assert check["outcome"] == "session_unavailable"
                    assert "seconds_connected" in check["diagnostic"]
                    assert check["retry_at"] == check["checked_at"] + 10_000
                    row.eligibility = {**check, "retry_at": now - 1}
                timer_restored = True
            expected_guard = {
                "has_teammate": "has_teammate",
                "unknown_team": "team_unavailable",
                "kd_tied": "non_positive_kd",
                "p09_kd_losing": "non_positive_kd",
                "incomplete_combat": "combat_unavailable",
                "combat_missing_evidence": "combat_unavailable",
            }.get(outcome)
            if expected_guard is not None:
                requests.clear()
                await deliver(sessions, client, project, settings)
                async with sessions() as db:
                    row = await db.scalar(select(Decision).where(Decision.project_id == project))
                    assert row.state == "cancelled" and row.external_id is None
                    assert row.eligibility["outcome"] == expected_guard
                    if expected_guard == "non_positive_kd":
                        assert row.eligibility["combat_kills"] == len(feed)
                        assert row.eligibility["combat_deaths"] == len(feed) + (
                            outcome == "p09_kd_losing"
                        )
                assert not submitted and f"/players/{sid}/stats" not in requests
                if outcome in {"has_teammate", "unknown_team"}:
                    assert f"/players/{sid}/kill-feed" not in requests
                if outcome == "p09_kd_losing":
                    assert requests.count(f"/players/{sid}/kill-feed") == 4
                return
            if outcome == "stats_error":
                from app.clients.rustapp.exceptions import RustAppHTTPError

                with pytest.raises(RustAppHTTPError):
                    await deliver(sessions, client, project, settings)
                assert not submitted
                return
            if outcome in {
                "three_hours",
                "long_playtime",
                "incomplete_year",
                "combined_three_hours",
            }:
                await deliver(sessions, client, project, settings)
                async with sessions() as db:
                    row = await db.scalar(select(Decision).where(Decision.project_id == project))
                    player = await db.get(Player, (project, sid))
                    assert row.state == "cancelled"
                    failure = {
                        "incomplete_year": "incomplete_stats",
                    }.get(outcome)
                    assert player.is_whitelisted == (failure is None)
                    assert row.eligibility["outcome"] == (failure or "protected")
                    if outcome == "combined_three_hours":
                        assert row.eligibility["active_session_ms"] == 100_000
                        assert row.eligibility["project_ms"] == 2.98 * 3_600_000 + 100_000
                assert not submitted
                return
            if outcome in {"new_session", "other_server", "became_licensed", "unknown_license"}:
                if outcome == "new_session":
                    async with sessions.begin() as db:
                        await save_presence(db, project, {sid: "offline"}, (now - 1) * 1_000_000)
                        await save_presence(
                            db,
                            project,
                            {sid: "online"},
                            now * 1_000_000,
                            server_info={sid: (163, True)},
                        )
                if outcome == "other_server":
                    profile["server_id"] = 164
                if outcome == "became_licensed":
                    profile["last_no_license"] = False
                if outcome == "unknown_license":
                    profile["last_no_license"] = None
                await deliver(sessions, client, project, settings)
                async with sessions() as db:
                    row = await db.scalar(select(Decision).where(Decision.project_id == project))
                    assert row.state == "cancelled"
                    assert row.eligibility["outcome"] == {
                        "new_session": "session_changed",
                        "other_server": "server_changed",
                        "became_licensed": "client_unconfirmed",
                        "unknown_license": "client_unconfirmed",
                    }[outcome]
                assert not submitted
                return
            if outcome in {"missing_ip", "already_banned", "observe"}:
                await deliver(sessions, client, project, settings)
                expected = {
                    "missing_ip": "failed",
                    "already_banned": "superseded",
                    "observe": "recorded",
                }
                async with sessions() as db:
                    row = await db.scalar(select(Decision).where(Decision.project_id == project))
                    assert row.state == expected[outcome]
                    assert await db.get(TelegramBanNotification, (row.id, group_id)) is None
                assert not submitted
                assert "паттерн=P05" in caplog.text and "жертв" in caplog.text
                assert "Блокировка подтверждена" not in caplog.text
                return
            if outcome == "local_counter_failure":

                async def fail_before_send(request):
                    if request.method == "PUT":
                        raise RustAppRequestNotSent("test counter failure")

                http.event_hooks["request"].append(fail_before_send)
                with pytest.raises(RustAppRequestNotSent):
                    await deliver(sessions, client, project, settings)
                async with sessions() as db:
                    row = await db.scalar(select(Decision).where(Decision.project_id == project))
                    assert row.state == "pending"
                assert submitted == []
                return
            if outcome == "pause_before_send":

                async def disable_during_stats(request):
                    if request.url.path.endswith("/stats"):
                        async with sessions.begin() as db:
                            await set_autoban(db, project, False)

                http.event_hooks["request"].append(disable_during_stats)
                await deliver(sessions, client, project, settings)
                assert not submitted
                async with sessions.begin() as db:
                    row = await db.scalar(select(Decision).where(Decision.project_id == project))
                    assert row.state == "pending"
                    await set_autoban(db, project, True)
                http.event_hooks["request"].remove(disable_during_stats)
            with pytest.raises(RustAppTimeoutError):
                await deliver(sessions, client, project, settings)
            if outcome == "confirmed":
                assert requests.count(f"/players/{sid}/details") == 2  # only during collection
            if outcome == "different_timer_session":
                assert requests.count(f"/players/{sid}/details") == 3
            if outcome == "missing_live_hours":
                assert requests.count(f"/players/{sid}/details") == 2  # initial failure and retry
            assert "Отправка бессрочного бана" in caplog.text
            assert "Блокировка подтверждена" not in caplog.text
            await deliver(sessions, client, project, settings)
            async with sessions() as db:
                row = await db.scalar(select(Decision).where(Decision.project_id == project))
                assert await db.get(TelegramBanNotification, (row.id, group_id)) is None
            if outcome != "confirmed_without_telegram":
                async with sessions.begin() as db:
                    assert (
                        await handle_subscription(db, command(group_id, "/start@other"), "bot")
                        is None
                    )
                    for chat_id in chat_ids:
                        assert await handle_subscription(db, command(chat_id, "/start@bot"), "bot")
                    assert await handle_subscription(db, command(private_id, "/start"), "bot")
            async with sessions.begin() as db:
                if outcome == "confirmed_after_exit":
                    await save_presence(db, project, {sid: "offline"}, (now + 1) * 1_000_000)
                    requests.clear()
                    await sync_bans(db, client, project)
                    await reconcile(db, client, project, 163, cached_only=True)
                    assert requests == ["/ban/browse"]
                else:
                    await reconcile(db, client, project, 163)
                    await sync_bans(db, client, project)
                row = await db.scalar(select(Decision).where(Decision.project_id == project))
                decision_id = row.id
                assert row.state == ("failed" if outcome == "wrong_ip" else "confirmed")
                assert row.external_id == 789 and row.ban_ip == session_ip
                reference = await db.get(ReferenceBan, (project, 789))
                assert reference.eligible == (outcome != "wrong_ip")
            assert len(submitted) == 1 and submitted[0]["reason"] == "Чит"
            assert submitted[0]["server_ids"] == [] and "expired_at" not in submitted[0]
            assert submitted[0]["ban_ip_active"] is True and submitted[0]["ban_ip"] == session_ip
            assert ("Блокировка подтверждена RustApp" in caplog.text) == (outcome != "wrong_ip")
            assert "паттерн=P05" in caplog.text and "жертв" in caplog.text and sid in caplog.text
            assert session_ip not in caplog.text

            async with sessions() as db:
                notices = await db.scalars(
                    select(TelegramBanNotification).where(
                        TelegramBanNotification.decision_id == decision_id
                    )
                )
                if outcome in {"wrong_ip", "confirmed_without_telegram"}:
                    assert not list(notices)
                    return
                assert {notice.chat_id for notice in notices} == set(chat_ids)

            async with sessions.begin() as db:
                assert await handle_subscription(db, command(stopped_id, "/stop"), "bot")
                assert await db.get(TelegramSubscription, stopped_id) is None
                assert await handle_subscription(db, command(stopped_id, "/start"), "bot")

            payloads = []

            def telegram_reply(request):
                assert request.url.host == "api.telegram.org"
                assert request.url.path.endswith("/sendMessage")
                payloads.append(json.loads(request.content))
                if len(payloads) == 1:
                    return httpx2.Response(
                        429, json={"ok": False, "parameters": {"retry_after": 42}}
                    )
                if payloads[-1]["chat_id"] == blocked_id:
                    return httpx2.Response(403, json={"ok": False})
                return httpx2.Response(200, json={"ok": True, "result": {"message_id": 23}})

            token = SecretStr("123:fake-telegram-token")
            async with httpx2.AsyncClient(
                transport=httpx2.MockTransport(telegram_reply)
            ) as telegram:
                with pytest.raises(TelegramError) as error:
                    await send_next_notification(sessions, telegram, token)
                assert error.value.retry_after == 42
                for _ in range(2):
                    assert await send_next_notification(sessions, telegram, token) == (
                        decision_id,
                        23,
                    )
                assert await send_next_notification(sessions, telegram, token) is None
                assert await send_next_notification(sessions, telegram, token) is None

            async with sessions() as db:
                assert await db.get(TelegramSubscription, blocked_id) is None

            first, second, private, blocked = payloads
            assert (
                first == second and first["chat_id"] == group_id and first["parse_mode"] == "HTML"
            )
            assert private["chat_id"] == private_id and blocked["chat_id"] == blocked_id
            assert first["reply_markup"]["inline_keyboard"][0][0]["url"] == (
                f"https://rustapp.io/{project}/players?player={sid}"
            )
            message = first["text"]
            for value in ("Игрок &lt;&amp;&gt;", sid, "Чит", "P05", "жертв", "#789", "Вердикт"):
                assert value in message
            assert session_ip not in message
    finally:
        async with sessions.begin() as db:
            for chat_id in chat_ids:
                await unsubscribe(db, chat_id)
        await engine.dispose()


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_ban_sync_reads_existing_page_in_batch_and_backfills_cached_date():
    project = uuid4().int % (2**30) + 1
    steam_id = "76561198000000099"
    now = now_ms()
    rows = [
        {
            "id": index + 1,
            "created_at": now - index,
            "project_id": project,
            "steam_id": steam_id,
            "reason": "чит",
            "computed_is_active": True,
            "server_ids": [],
        }
        for index in range(50)
    ]

    def handle(request):
        assert request.url.path == "/ban/browse" and request.url.params["page"] == "0"
        return httpx2.Response(200, json={"page": 0, "results": rows})

    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    settings = Settings(_secrets_dir=None, rustapp_access_token="test", rustapp_project_id=project)
    selects = []

    def count_reads(_connection, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().startswith("SELECT"):
            selects.append(statement)

    try:
        async with create_rustapp_http_client(
            settings, transport=httpx2.MockTransport(handle)
        ) as http:
            client = RustAppClient(http)
            async with sessions.begin() as db:
                await sync_bans(db, client, project)
                await archive(
                    db, project, steam_id, "details", {"player": {"steam_data": {"signed_at": now}}}
                )
            event.listen(engine.sync_engine, "before_cursor_execute", count_reads)
            async with sessions.begin() as db:
                await sync_bans(db, client, project)
            assert len(selects) == 2
            async with sessions() as db:
                record = await db.get(ReferenceBan, (project, 50))
                assert record.signed_at == now
    finally:
        await engine.dispose()


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_registration_or_melee_bans_cannot_seed_other_bans():
    from app.services.moderation.bans import usable_ban

    project = uuid4().int % (2**30) + 1
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    try:
        async with sessions.begin() as db:
            sid = "76561198000000001"
            decision = Decision(
                project_id=project,
                steam_id=sid,
                server_id=163,
                connected_at=1,
                action="ban",
                state="confirmed",
                primary_pattern="P02",
                matches={},
                external_id=123,
            )
            db.add(decision)
            await db.flush()
            ban = dict(
                project_id=project, steam_id=sid, id=123, computed_is_active=True, reason="чит"
            )
            assert not await usable_ban(
                db, project, {**ban, "comment": f"rustapp-addon:{decision.id}:P02"}
            )
            assert not await usable_ban(db, project, {**ban, "comment": "изменено в панели"})
            assert await usable_ban(
                db, project, {**ban, "id": 124, "comment": "проверено модератором"}
            )
            assert not await usable_ban(
                db, project, {**ban, "id": 124, "computed_is_active": False}
            )
            historical_melee = Decision(
                project_id=project,
                steam_id=sid,
                server_id=163,
                connected_at=2,
                action="ban",
                state="confirmed",
                primary_pattern="P09",
                matches={"P09": {"evidence": {"kills": [{"weapon": "hatchet"}]}}},
                external_id=125,
            )
            db.add(historical_melee)
            await db.flush()
            assert not await usable_ban(db, project, {**ban, "id": 125})
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "changed_field",
    [
        {"server_ids": [163]},
        {"expired_at": 1795641400000},
        {"ban_ip_active": False},
        {"ban_ip": "192.0.2.2"},
        {"ban_ip": None},
        {"computed_is_active": False},
    ],
)
def test_partial_ban_does_not_cover_requested_ban(changed_field):
    target_ip = "192.0.2.1"
    permanent = {
        "server_ids": [],
        "ban_ip": target_ip,
        "computed_is_active": True,
        "ban_ip_active": True,
    }
    assert covers_requested_ban(permanent, target_ip)
    assert not covers_requested_ban({**permanent, **changed_field}, target_ip)


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
@pytest.mark.parametrize(
    "trust_reason",
    [
        "snapshot_license",
        "profile_license",
        "observed_playtime",
        "archived_playtime",
        "under_limit",
        "stale_listener",
    ],
)
async def test_whitelist_stops_player_requests(trust_reason):
    from datetime import UTC, datetime

    from app.models import Player, PlayerData, PlayerIP, PlayerReport
    from app.schemas.rustapp.players import RustAppPlayer
    from app.services.rustapp.player_snapshots import save_player_snapshot

    project = uuid4().int % (2**30) + 1
    steam_id = "76561198000000099"
    now = now_ms()
    duration = 3 * 60 * 60 * 1000
    joined_at = now - duration - 1000
    ip = "192.0.2.5"
    requests = []

    def handle(request):
        assert not request.url.path.endswith("/session-history")
        requests.append(request.url.path.rsplit("/", 1)[-1])
        if request.url.path == "/ban/browse":
            assert "steam_id" not in request.url.params
            return httpx2.Response(
                200,
                json={
                    "page": 0,
                    "results": [
                        {
                            "id": 25,
                            "project_id": project,
                            "steam_id": steam_id,
                            "created_at": now,
                            "reason": "чит",
                            "computed_is_active": True,
                            "server_ids": [],
                        }
                    ],
                },
            )
        data = {
            "details": {
                "player": {
                    "project_id": project,
                    "steam_id": steam_id,
                    "created_at": joined_at,
                    "status": "online",
                    "server_id": 163,
                    "last_no_license": False if trust_reason == "profile_license" else True,
                }
            },
            "stats": {"kills": {}},
            "checks": {"total": 2},
            "reports": {
                "page": 0,
                "results": [
                    {"id": 33, "target_steam_id": steam_id, "created_at": now, "reason": "чит"}
                ],
            },
            "ip-history": {
                "page": 0,
                "results": [
                    {"ip": ip, "created_at": joined_at, "project_id": project},
                    {"ip": "192.0.2.99", "created_at": joined_at, "project_id": -1},
                ],
            },
            "kill-feed": {"page": 0, "results": []},
        }
        return httpx2.Response(200, json=data[requests[-1]])

    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    config = Settings(rustapp_access_token="test", rustapp_project_id=project)
    try:
        # Simulate a job already queued before a newer snapshot marks the player as trusted.
        async with sessions.begin() as db:
            await enqueue(db, project, [steam_id], seed=False)
            started_at = (
                joined_at if trust_reason in {"observed_playtime", "stale_listener"} else now - 500
            )
            confirmed_at = now if trust_reason != "stale_listener" else started_at + 1000
            await confirm_presence_connection(db, project, confirmed_at)
            await save_presence(
                db,
                project,
                {steam_id: "online"},
                started_at * 1_000_000,
                server_info={steam_id: (163, True)},
            )
            if trust_reason in {"archived_playtime", "under_limit"}:
                prior_start = now - 2 * duration
                prior_end = prior_start + (
                    duration + 10
                    if trust_reason == "archived_playtime"
                    else duration - 30 * 60 * 1000
                )
                db.add(
                    PlayerSession(
                        project_id=project,
                        steam_id=steam_id,
                        server_id=164,
                        connected_at=prior_start,
                        payload={
                            "project_id": project,
                            "steam_id": steam_id,
                            "server_id": 164,
                            "connected_at": prior_start,
                            "joined_at": prior_start,
                            "disconnected_at": prior_end,
                        },
                    )
                )
        if trust_reason == "snapshot_license":
            await save_player_snapshot(
                sessions,
                project_id=project,
                observed_at=datetime.now(UTC),
                players=[
                    RustAppPlayer(
                        steam_id=steam_id,
                        project_id=project,
                        last_no_license=False,
                        status="online",
                    )
                ],
            )
        async with create_rustapp_http_client(
            config, transport=httpx2.MockTransport(handle)
        ) as http:
            async with sessions.begin() as db:
                job = await db.get(CollectionJob, (project, steam_id), with_for_update=True)
                await collect(db, RustAppClient(http), job, ModerationSettings())
            async with sessions.begin() as db:
                job = await db.get(CollectionJob, (project, steam_id))
                player = await db.get(Player, (project, steam_id))
                data = await db.get(PlayerData, (project, steam_id))
                if trust_reason == "stale_listener":
                    assert not player.is_whitelisted
                    assert data is None and requests == []
                    return
                if trust_reason in {"under_limit", "observed_playtime", "archived_playtime"}:
                    assert not player.is_whitelisted
                    assert set(data.responses) == {
                        "details",
                        "stats",
                        "checks",
                        "reports",
                        "ip-history",
                        "kill-feed",
                    }
                    assert data.responses["checks"]["payload"] == {"total": 2}
                    assert (await db.get(PlayerReport, (project, 33))).steam_id == steam_id
                    assert await db.get(PlayerIP, (project, steam_id, ip))
                    assert await db.get(PlayerIP, (project, steam_id, "192.0.2.99")) is None
                    assert job.playtime_due_at > now_ms()
                    requests.clear()
                    await collect(db, RustAppClient(http), job, ModerationSettings())
                    assert requests == ["details", "kill-feed"]
                    # A new entry checks /details before selecting the annual stats window.
                    job.requested_at = now_ms() + 100
                    requests.clear()
                    await collect(db, RustAppClient(http), job, ModerationSettings())
                    assert requests == ["details", "stats", "kill-feed"]
                else:
                    assert player.is_whitelisted and job.due_at is None
                    assert player.whitelist_reason == "license"
                    expected_requests = {
                        "snapshot_license": [],
                        "profile_license": ["details"],
                    }
                    assert requests == expected_requests[trust_reason]
                    await enqueue(db, project, [steam_id], seed=False)
                    assert job.due_at is None
            if trust_reason in {"snapshot_license", "profile_license"}:
                requests.clear()
                async with sessions.begin() as db:
                    await sync_bans(db, RustAppClient(http), project)
                assert requests == ["browse"]
    finally:
        await engine.dispose()
