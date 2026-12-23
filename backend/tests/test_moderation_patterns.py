from dataclasses import replace
from datetime import UTC, datetime

import pytest

from app.clients.rustapp.exceptions import RustAppResponseError
from app.clients.rustapp.moderation import Profile, parse_cheat_report, parse_kill
from app.models import CollectionJob, Decision
from app.services.moderation import eligibility, kill_feed
from app.services.moderation.evaluate import KILL_PATTERNS, current_match, evaluate, outcome
from app.services.moderation.facts import MINUTE, Ban, CheatReport, Facts, Kill, Patterns, Session
from app.services.moderation.kill_feed import PAGE_LIMIT, update_coverage
from app.services.moderation.patterns.recent_registration_match import deadline

SID = "76561198000000000"
START = 1000 * MINUTE


def example() -> Facts:
    session = Session(
        project_id=1,
        server_id=163,
        steam_id=SID,
        is_license=False,
        connected_at=START,
        joined_at=START + 100,
    )
    return Facts(
        SID,
        session,
        START,
        True,
        12345,
        True,
        START + MINUTE,
        (),
        (),
        kill_feed_covered_from=START,
        reports=(CheatReport(id=21, at=START + 2000, reason="ЧиТ"),),
    )


def hits(count=5):
    return tuple(
        Kill(
            id=event_number,
            created_at=START + 1000 + event_number,
            victim=str(int(SID) + 1 + event_number),
            weapon="rifle.ak",
            head=True,
            distance=50,
            head_hits_only=2,
        )
        for event_number in range(count)
    )


def test_registration_requires_same_prior_ban_for_both_rules():
    ctx = replace(
        example(),
        bans=(
            Ban(1, "other", START - 32 * 24 * 60 * MINUTE, 12345, 163, True),
            Ban(2, "recent", START - 1, 999999, 163, True),
        ),
    )
    rules = Patterns()
    result = evaluate(ctx, rules, entry=True)
    assert set(result) == {"P01", "P04"}
    assert outcome({"P01": result["P01"]}) == ("P01", "observe")
    ctx = replace(ctx, bans=(Ban(3, "recent", START - 60 * MINUTE, 72345, 163, True),))
    result = evaluate(ctx, rules, entry=True)
    assert outcome(result) == ("P02", "review")
    assert result["P02"]["evidence"]["bans"][0]["id"] == 3
    result = evaluate(ctx, Patterns.model_validate({"P01": {"action": "off"}}), entry=True)
    assert "P02" not in result


def test_registration_uses_calendar_month_with_last_day_clamping():
    def timestamp(month, day):
        return int(datetime(2026, month, day, 12, tzinfo=UTC).timestamp()) * 1000

    rule = Patterns().P02
    assert deadline(timestamp(1, 31) + 123, rule) == timestamp(2, 28) + 123
    assert deadline(timestamp(7, 20), rule) == timestamp(8, 20)
    ctx = replace(
        example(),
        first_seen=timestamp(2, 28),
        bans=(Ban(1, "previous", timestamp(1, 31), 12345, 163, True),),
    )
    assert "P02" in evaluate(ctx, Patterns(), entry=True)
    assert "P02" not in evaluate(
        replace(ctx, first_seen=ctx.first_seen + 1), Patterns(), entry=True
    )


@pytest.mark.parametrize("code", ["P03", "P04", "P05", "P06", "P07", "P09"])
def test_each_selected_rule_can_be_the_only_reason(code):
    rules = Patterns.model_validate(
        {pattern: {"action": "off"} for pattern in Patterns.model_fields if pattern != code}
    )
    ctx = replace(
        example(), kills=hits(), bans=(Ban(1, "previous", START - 5 * MINUTE, None, 163, True),)
    )
    result = evaluate(ctx, rules, entry=code == "P04")
    assert outcome(result) == (code, "ban")
    assert set(result) == {code}


def test_repeated_victim_ratio_and_end_of_first_ten_minutes():
    ctx = replace(
        example(), kills=tuple(kill.model_copy(update={"victim": "same"}) for kill in hits())
    )
    assert set(evaluate(ctx, Patterns(), entry=False)) == {"P07"}
    ctx = replace(ctx, kills=hits(), at=ctx.session.joined_at + 10 * MINUTE)
    assert "P03" not in evaluate(ctx, Patterns(), entry=False)
    assert not evaluate(
        replace(ctx, session=ctx.session.model_copy(update={"is_license": None})),
        Patterns(),
        entry=False,
    )


def test_p07_rejects_truncated_window_and_extends_overlapping_pages():
    job = CollectionJob()
    latest_minute = START + MINUTE
    rows = [{"created_at": latest_minute - index} for index in range(PAGE_LIMIT)]
    update_coverage(job, {}, rows, start=START, end=latest_minute)
    assert job.kill_feed_covered_from == latest_minute - PAGE_LIMIT + 2
    victim = "same"
    shot_series = tuple(kill.model_copy(update={"victim": victim}) for kill in hits())
    facts = replace(example(), kills=shot_series, kill_feed_covered_from=job.kill_feed_covered_from)
    assert "P07" not in evaluate(facts, Patterns(), entry=False)

    update_coverage(job, {}, [], start=START, end=latest_minute + 1)
    assert "P07" in evaluate(
        replace(facts, kill_feed_covered_from=job.kill_feed_covered_from), Patterns(), entry=False
    )
    rows = [{"created_at": row["created_at"] + 2 * MINUTE} for row in rows]
    update_coverage(job, {}, rows, start=START, end=latest_minute + 2 * MINUTE)
    assert job.kill_feed_covered_from > latest_minute


def test_unknown_visibility_and_partial_damage_history():
    profile = Profile(steam_id=SID, project_id=1, created_at=1, steam={"profile_private": True})
    assert not profile.private_without_date
    victim = "76561198000000001"
    hit = {
        "attacker_steam_id": SID,
        "target_steam_id": victim,
        "hp_old": 50,
        "hp_new": 0,
        "bone": "head",
    }
    row = {
        "id": 1,
        "created_at": START,
        "initiator": {"steam_id": SID},
        "target": {"steam_id": victim},
        "hit_history": [hit, hit, {**hit, "attacker_steam_id": victim, "bone": "chest"}],
    }
    assert parse_kill(row, SID).head_hits_only == 2
    row["hit_history"].append({**hit, "hp_new": None})
    assert parse_kill(row, SID).head_hits_only == 0


def test_partial_configuration_preserves_thresholds():
    config = Patterns.model_validate({"P03": {"action": "review"}, "P04": {"version": 2}})
    assert config.P03.minutes == 10 and config.P04.minutes == 15


def test_combat_confirmation_accepts_later_cheat_report_in_same_window():
    ctx = replace(example(), kills=hits(), at=START + 1005)
    assert {"P06", "P07"}.isdisjoint(evaluate(ctx, Patterns(), entry=False))
    ctx = replace(ctx, at=START + 2000)
    result = evaluate(ctx, Patterns(), entry=False)
    assert {"P06", "P07"} <= result.keys()
    assert result["P07"]["evidence"]["reports"][0]["id"] == 21
    for reason in ("ЧиТ", "ChEaT", " cheat "):
        assert parse_cheat_report(
            {
                "id": 7,
                "created_at": ctx.at,
                "server_id": 163,
                "target_steam_id": SID,
                "reason": reason,
            },
            SID,
            163,
        )
    assert not parse_cheat_report(
        {"id": 7, "created_at": ctx.at, "server_id": 163, "target_steam_id": SID, "reason": "chat"},
        SID,
        163,
    )
    assert "P09" not in evaluate(replace(ctx, kills=hits(3)), Patterns(), entry=False)
    body_kills = tuple(kill.model_copy(update={"head": False}) for kill in hits(4))
    assert "P09" in evaluate(replace(ctx, kills=body_kills), Patterns(), entry=False)


def test_headshot_pair_and_rapid_kills_count_distinct_victims():
    kills = tuple(
        kill.model_copy(
            update={"head_hits_only": 3, "distinct_head_hits_only": 3, "weapon": "pistol.m92"}
        )
        for kill in hits(4)
    )
    ctx = replace(example(), kills=kills)
    assert {"P10", "P12"} <= evaluate(ctx, Patterns(), entry=False).keys()
    repeats = tuple(kill.model_copy(update={"victim": kills[0].victim}) for kill in kills)
    assert {"P10", "P12"}.isdisjoint(evaluate(replace(ctx, kills=repeats), Patterns(), entry=False))
    malformed_times = tuple(
        kill.model_copy(update={"distinct_head_hits_only": 2}) for kill in kills
    )
    assert "P10" not in evaluate(replace(ctx, kills=malformed_times), Patterns(), entry=False)


def test_victim_reports_must_follow_deaths_and_current_session_must_be_under_an_hour():
    kills = hits(2)
    reports = tuple(
        CheatReport(id=kill.id + 21, at=kill.created_at + 1000, author=kill.victim, reason="CheAt")
        for kill in kills
    )
    ctx = replace(example(), kills=kills, reports=reports, session_started_at=START)
    evidence = evaluate(ctx, Patterns(), entry=False)["P11"]["evidence"]
    assert [report["kill_id"] for report in evidence["reports"]] == [0, 1]
    assert "P11" not in evaluate(
        replace(ctx, session_started_at=ctx.at - 60 * MINUTE), Patterns(), entry=False
    )
    wrong_reports = (reports[0], reports[1].model_copy(update={"author": reports[0].author}))
    assert "P11" not in evaluate(replace(ctx, reports=wrong_reports), Patterns(), entry=False)
    early_reports = tuple(report.model_copy(update={"at": START + 200}) for report in reports)
    assert "P11" not in evaluate(replace(ctx, reports=early_reports), Patterns(), entry=False)


def test_private_profile_location_has_two_independent_variants():
    ctx = replace(
        example(),
        kills=hits(1),
        network=("PJSC Rostelecom", "RU", "Tambov"),
        whitelisted_online_kills=frozenset({0}),
    )
    assert (
        evaluate(ctx, Patterns(), entry=False)["P13"]["evidence"]["variant"] == "whitelisted_victim"
    )
    ctx = replace(ctx, whitelisted_online_kills=frozenset())
    assert "P13" not in evaluate(ctx, Patterns(), entry=False)
    ctx = replace(ctx, kills=hits(3))
    assert (
        evaluate(ctx, Patterns(), entry=False)["P13"]["evidence"]["variant"] == "distinct_victims"
    )
    assert "P13" not in evaluate(
        replace(ctx, network=("PJSC Rostelecom", "RU", "Tver")), Patterns(), entry=False
    )


@pytest.mark.parametrize(
    "weapon", ["rifle.ak.ice", "pistol.semiauto", "shotgun.pump", "bow.hunting", "crossbow"]
)
def test_all_kill_patterns_use_recognized_ranged_weapons(weapon):
    kills = tuple(
        kill.model_copy(
            update={"weapon": weapon, "head_hits_only": 3, "distinct_head_hits_only": 3}
        )
        for kill in hits(10)
    )
    reports = tuple(
        CheatReport(id=kill.id, at=kill.created_at + 1000, author=kill.victim, reason="чит")
        for kill in kills
    )
    facts = replace(
        example(), kills=kills, reports=reports, session_started_at=START,
        network=("PJSC Rostelecom", "RU", "Tambov"), whitelisted_online_kills=frozenset({0}),
    )
    rules = Patterns()
    matches = evaluate(facts, rules, entry=False)
    assert set(matches) == KILL_PATTERNS - {"P17"}
    assert all(current_match(code, match, rules) for code, match in matches.items())
    for melee in ("hatchet", "stone.pickaxe", "spear.wooden", "rifle.unknown", "pistol.water", ""):
        melee_kills = tuple(kill.model_copy(update={"weapon": melee}) for kill in kills)
        assert not evaluate(replace(facts, kills=melee_kills), rules, entry=False)
        # Even an old record with deliberately matching rule settings needs valid weapons.
        for code, match in matches.items():
            invalid = {
                **match, "evidence": {**match["evidence"], "kills": [melee_kills[0].model_dump()]}
            }
            assert not current_match(code, invalid, rules)


async def test_ban_kd_excludes_melee_kills_without_removing_pvp_deaths(monkeypatch):
    victim = "76561198000000001"
    rows = [
        {
            "id": event, "created_at": START, "project_id": 1, "server_id": 163,
            "weapon": weapon, "initiator": {"steam_id": attacker}, "target": {"steam_id": target},
        }
        for event, weapon, attacker, target in (
            (1, "crossbow", SID, victim),
            (2, "hatchet", SID, victim),
            (3, "stone.pickaxe", victim, SID),
        )
    ]

    async def read(*args, **kwargs):
        return {"page": 0, "results": rows}

    monkeypatch.setattr(kill_feed, "read", read)
    result = await kill_feed.pvp_counts(None, 1, 163, SID, START, START, expected_kills={1})
    assert result == (1, 1)
    with pytest.raises(RustAppResponseError, match="не содержит убийств"):
        await kill_feed.pvp_counts(None, 1, 163, SID, START, START, expected_kills={1, 2})


def research_hits(count: int = 10) -> tuple[Kill, ...]:
    return tuple(
        kill.model_copy(update={"distinct_head_hits_only": 2 if i < 2 else 0})
        for i, kill in enumerate(hits(count))
    )


@pytest.mark.parametrize("code", ["P14", "P15", "P16"])
def test_research_pattern_can_autoban_independently(code):
    rules = Patterns.model_validate(
        {pattern: {"action": "off"} for pattern in Patterns.model_fields if pattern != code}
    )
    result = evaluate(replace(example(), kills=research_hits()), rules, entry=False)
    assert set(result) == {code}
    assert outcome(result) == (code, "ban")
    assert current_match(code, result[code], rules)
    assert not evaluate(replace(example(), kills=research_hits()), rules, entry=True)


def test_research_patterns_require_distinct_victims_and_hits():
    ctx = replace(example(), kills=research_hits())
    rules = Patterns()
    for field, value in [
        ("victim", "same"),
        ("distinct_head_hits_only", 1),
        ("head_hits_only", 0),
        ("head", False),
        ("weapon", "hatchet"),
        ("created_at", START - 1),
    ]:
        kills = tuple(kill.model_copy(update={field: value}) for kill in ctx.kills)
        assert {"P14", "P15", "P16"}.isdisjoint(
            evaluate(replace(ctx, kills=kills), rules, entry=False)
        )


def test_p15_requires_coverage_minimum_sample_and_ratio():
    ctx = replace(example(), kills=research_hits())
    rules = Patterns()
    assert "P15" in evaluate(ctx, rules, entry=False)
    for invalid in (
        replace(ctx, kill_feed_covered_from=None),
        replace(ctx, kill_feed_covered_from=START + 101),
        replace(ctx, kills=research_hits(9)),
        replace(ctx, kills=research_hits(14)),  # 2/14 is less than 15%.
        replace(ctx, kills=(ctx.kills[0],) * 10),  # Duplicate events are not a sample.
    ):
        assert "P15" not in evaluate(invalid, rules, entry=False)


def test_p16_requires_distance_for_repeated_victims():
    ctx = replace(example(), kills=research_hits())
    kills = (ctx.kills[0].model_copy(update={"distance": 49.9}), *ctx.kills[1:])
    assert "P14" in evaluate(replace(ctx, kills=kills), Patterns(), entry=False)
    assert "P16" not in evaluate(replace(ctx, kills=kills), Patterns(), entry=False)


def test_research_rule_respects_session_and_action():
    ctx = replace(example(), kills=research_hits())
    rules = Patterns.model_validate({"P14": {"action": "off"}, "P15": {"action": "review"}})
    result = evaluate(ctx, rules, entry=False)
    assert "P14" not in result
    assert outcome({"P15": result["P15"]}) == ("P15", "review")
    old_session = replace(ctx, session_started_at=START + 2000)
    assert {"P14", "P15", "P16"}.isdisjoint(evaluate(old_session, Patterns(), entry=False))


async def test_p15_preban_verification_rejects_changed_denominator(monkeypatch):
    ctx = replace(example(), kills=research_hits())
    match = evaluate(ctx, Patterns(), entry=False)["P15"]
    decision = Decision(
        project_id=1,
        server_id=163,
        steam_id=SID,
        connected_at=START,
        joined_at=START + 100,
    )

    async def counts(*args, **kwargs):
        assert kwargs["expected_kills"] == {kill.id for kill in ctx.kills}
        return 11, 1

    monkeypatch.setattr(eligibility, "pvp_counts", counts)
    blocker = await eligibility.ban_kd_blocker(None, decision, "P15", match)
    assert blocker["outcome"] == "combat_unavailable"

    async def unchanged(*args, **kwargs):
        return 10, 1

    monkeypatch.setattr(eligibility, "pvp_counts", unchanged)
    assert await eligibility.ban_kd_blocker(None, decision, "P15", match) is None


@pytest.mark.parametrize('weapon', ['bow.hunting', 'bow.compound'])
def test_p17_single_bow_kill_strict_distance_and_current_session(weapon):
    kill = hits(1)[0].model_copy(update={'weapon': weapon, 'distance': 50.01, 'head': False})
    ctx = replace(example(), kills=(kill,), reports=())
    rules = Patterns()
    result = evaluate(ctx, rules, entry=False)
    assert 'P17' in KILL_PATTERNS and outcome(result) == ('P17', 'ban')
    assert current_match('P17', result['P17'], rules)
    assert not evaluate(replace(ctx, session_started_at=kill.created_at + 1), rules, entry=False)
    assert not evaluate(ctx, Patterns.model_validate({'P17': {'action': 'off'}}), entry=False)
    for change in ({'distance': 50}, {'distance': None}, {'distance': 49.99},
                   {'weapon': 'crossbow'}, {'weapon': 'rifle.ak'}, {'weapon': 'hatchet'}):
        other = kill.model_copy(update=change)
        assert not evaluate(replace(ctx, kills=(other,)), rules, entry=False)
        result['P17']['evidence']['kills'] = [other.model_dump()]
        assert not current_match('P17', result['P17'], rules)


@pytest.mark.parametrize(
    ('signed_at', 'expected'),
    [
        (None, False),
        (1549400400, False),  # Seconds instead of RustApp milliseconds.
        (1549400399999, False),
        (1549400400000, True),  # 2019-02-06 00:00:00 MSK
        (1549832399999, True),  # 2019-02-10 23:59:59.999 MSK
        (1549832400000, False),
    ],
)
def test_autoregistration_window(signed_at, expected):
    ctx = replace(example(), signed_at=signed_at, first_join=False, private_without_date=False)
    rules = Patterns.model_validate({'P01': {'tolerance_seconds': 259200}})
    result = evaluate(ctx, rules, entry=True)
    assert bool(result) is expected
    assert not evaluate(ctx, rules, entry=False)
    if expected:
        assert outcome(result) == ('P18', 'review')
        assert 'P18' not in KILL_PATTERNS
        assert current_match('P18', result['P18'], rules)
        assert result['P18']['evidence'] == {'signed_at': signed_at}
        result['P18']['evidence']['signed_at'] = 1549832400000
        assert not current_match('P18', result['P18'], rules)


def test_autoregistration_does_not_enable_first_join_rules_on_reconnect():
    signed_at = 1549400400000
    prior = Ban(7, 'other', START - 1, signed_at, 163, True)
    ctx = replace(example(), signed_at=signed_at, bans=(prior,), private_without_date=False)
    assert outcome(evaluate(ctx, Patterns(), entry=True)) == ('P18', 'review')
    returning = replace(ctx, first_join=False)
    assert set(evaluate(returning, Patterns(), entry=True)) == {'P18'}
    licensed = replace(ctx, session=ctx.session.model_copy(update={'is_license': True}))
    assert not evaluate(licensed, Patterns(), entry=True)
    off = Patterns.model_validate({'P18': {'action':'off'}})
    assert not evaluate(returning, off, entry=True)


def test_p01_trial_cannot_supply_a_recent_ban_to_p02():
    rules = Patterns()
    for gap in (60_001, 85_000, 100_000, 102_000, 120_000, 120_001):
        recent = Ban(1, 'other', START - 1, 12345 + gap, 163, True)
        facts = replace(example(), bans=(recent,), private_without_date=False)
        matches = evaluate(facts, rules, entry=True)
        if gap > 120_000:
            assert not matches
            continue
        assert set(matches) == {'P01'} and outcome(matches) == ('P01', 'observe')
        assert not current_match('P01', matches['P01'], rules)
        assert not evaluate(replace(facts, first_join=False), rules, entry=True)
        old = Ban(2, 'old', START - 35 * 24 * 60 * MINUTE, 12345, 163, True)
        actual = evaluate(replace(facts, bans=(recent, old)), rules, entry=True)
        assert set(actual) == {'P01'} and actual['P01']['evidence']['bans'][0]['id'] == 2



def test_registration_does_not_suppress_independent_bans():
    legacy = {"settings": {"action": "ban"}}
    for code in ("P01", "P02", "P18", "P19"):
        assert outcome({code: legacy}) == (code, "review")
        assert outcome({code: legacy, "P17": legacy}) == ("P17", "ban")
