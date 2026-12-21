from app.services.moderation.facts import (
    MINUTE,
    Facts,
    Kill,
    LongRangeHeadshotSeries,
    RepeatedHeadshotRatio,
    RepeatedHeadshotSeries,
    distinct,
    recent_ranged_kills,
)


def window_start(facts: Facts, minutes: int) -> int:
    return max(
        facts.at - minutes * MINUTE,
        facts.session.connected_at,
        facts.session.joined_at or 0,
        facts.session_started_at or 0,
    )


def window_kills(facts: Facts, start: int, minutes: int) -> list[Kill]:
    # Deduplicate events and never combine kills across sessions.
    return list({
        kill.id: kill
        for kill in recent_ranged_kills(facts, minutes)
        if kill.created_at >= start
    }.values())


def repeated(kill: Kill, hits: int) -> bool:
    return kill.head and kill.head_hits_only >= hits and kill.distinct_head_hits_only >= hits


def evaluate_series(facts: Facts, rule: RepeatedHeadshotSeries) -> dict | None:
    start = window_start(facts, rule.minutes)
    kills = [
        kill for kill in window_kills(facts, start, rule.minutes) if repeated(kill, rule.hits)
    ]
    if evidence := distinct(kills, rule.victims):
        return {**evidence, "window_start": start}
    return None


def evaluate_ratio(facts: Facts, rule: RepeatedHeadshotRatio) -> dict | None:
    start = window_start(facts, rule.minutes)
    # A truncated feed can inflate the measured ratio.
    if facts.kill_feed_covered_from is None or facts.kill_feed_covered_from > start:
        return None
    kills = window_kills(facts, start, rule.minutes)
    qualifying = [kill for kill in kills if repeated(kill, rule.hits)]
    if (
        len(kills) >= rule.kills
        and len({kill.victim for kill in qualifying}) >= rule.victims
        and 100 * len(qualifying) >= rule.percent * len(kills)
    ):
        return {
            "kills": [kill.model_dump() for kill in kills],
            "total": len(kills),
            "repeated_kills": len(qualifying),
            "window_start": start,
        }
    return None


def evaluate_distance(facts: Facts, rule: LongRangeHeadshotSeries) -> dict | None:
    start = window_start(facts, rule.minutes)
    kills = [
        kill
        for kill in window_kills(facts, start, rule.minutes)
        if kill.head and kill.distance is not None and kill.distance >= rule.meters
    ]
    repeated_victims = len({kill.victim for kill in kills if repeated(kill, rule.hits)})
    if repeated_victims >= rule.repeated_victims and (evidence := distinct(kills, rule.victims)):
        return {**evidence, "window_start": start, "repeated_victims": repeated_victims}
    return None
