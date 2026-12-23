import asyncio
import os
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.crud.moderation import claim_ban
from app.models import Decision


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_dispatch_has_no_quota_and_claims_one_decision_per_player():
    project = uuid4().int % (2**30) + 1
    address = "192.0.2.1"
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)

    async def claim(decision_id):
        async with sessions.begin() as db:
            return await claim_ban(db, project, decision_id, "P05", address)

    try:
        async with sessions.begin() as db:
            decisions = [
                Decision(
                    project_id=project,
                    steam_id=str(76561198000000000 + index % 5),
                    server_id=163,
                    connected_at=index,
                    action="ban",
                    state="pending",
                    primary_pattern="P05",
                    matches={},
                    ban_ip=address,
                )
                for index in range(6)
            ]
            db.add_all(decisions)
            await db.flush()
            ids = [decision.id for decision in decisions]
        permits = await asyncio.gather(*(claim(key) for key in ids))
        assert permits[1:5] == [True] * 4
        assert permits[0] != permits[5]
        assert not await claim(ids[1])
    finally:
        await engine.dispose()


@pytest.mark.skipif(not os.getenv("MODERATION_TEST_DB_URL"), reason="Требуется тестовая PostgreSQL")
async def test_live_p01_bounds_and_dependent_evidence():
    from app.crud.moderation import reference_bans, save_decision
    from app.crud.moderation_control import project_patterns, set_p01_tolerance
    from app.models import ReferenceBan
    from app.services.moderation.evaluate import evaluate
    from app.services.moderation.facts import Facts, Patterns, Session

    project = uuid4().int % (2**30) + 1
    engine = create_async_engine(os.environ["MODERATION_TEST_DB_URL"])
    sessions = async_sessionmaker(engine)
    session = Session(
        project_id=project,
        server_id=163,
        steam_id="76561198000000000",
        connected_at=1_800_000_000_000,
        is_license=False,
    )
    signed = session.connected_at - 10**10
    defaults = Patterns.model_validate({"P01": {"tolerance_seconds": 90, "version": 2}})
    try:
        async with sessions.begin() as db:
            assert await project_patterns(db, project, defaults) == defaults
            for i, gap in enumerate((-259200001, -259200000, 259200000, 259200001)):
                db.add(
                    ReferenceBan(
                        project_id=project,
                        ban_id=i + 1,
                        steam_id=str(int(session.steam_id) + 1 + i),
                        at=session.connected_at - 1000,
                        signed_at=signed + gap,
                        server_id=163,
                        pirated=True,
                        eligible=True,
                        payload={},
                    )
                )
            await set_p01_tolerance(db, project, 259200)
        async with sessions.begin() as db:
            rules = await project_patterns(db, project, defaults)
            assert rules.P01.version == 2 and rules.P01.tolerance_seconds == 259200
            assert await project_patterns(db, project + 1, defaults) == defaults
            bans = await reference_bans(db, project, signed, session, rules)
            facts = Facts(
                session.steam_id,
                session,
                session.connected_at,
                True,
                signed,
                False,
                session.connected_at,
                (),
                bans,
            )
            matches = evaluate(facts, rules, entry=True)
            assert [b["id"] for b in matches["P02"]["evidence"]["bans"]] == [2, 3]
            await save_decision(db, session, matches, rules)
            db.add(Decision(
                project_id=project, steam_id=str(int(session.steam_id) + 2),
                server_id=163, connected_at=session.connected_at - 2000, primary_pattern="P05",
                external_id=2, action="ban", state="confirmed", matches={}, verdict="inconclusive",
            ))
            filtered = await reference_bans(db, project, signed, session, rules)
            # The query also loads recent P04 references outside the P01 tolerance.
            updated = evaluate(replace(facts, bans=filtered), rules, entry=True)
            assert [b["id"] for b in updated["P01"]["evidence"]["bans"]] == [3]
            await set_p01_tolerance(db, project, 0)
        async with sessions.begin() as db:
            rules = await project_patterns(db, project, defaults)
            assert rules.P01.tolerance_seconds == 0
            assert not evaluate(facts, rules, entry=True)
            # A different entry match must not bring the outdated P02 back into scope.
            other = replace(facts, private_without_date=True, signed_at=None)
            fresh = evaluate(other, rules, entry=True)
            assert set(fresh) == {"P04"}
            await save_decision(db, session, fresh, rules)
            row = await db.scalar(select(Decision).where(
                Decision.project_id == project, Decision.steam_id == session.steam_id
            ))
            assert set(row.matches) == {"P04"} and row.primary_pattern == "P04"
    finally:
        await engine.dispose()
