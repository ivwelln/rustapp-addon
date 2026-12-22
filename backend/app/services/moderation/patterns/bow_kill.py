from math import isfinite

from app.services.moderation.facts import MINUTE, BowKill, Facts


def qualifies(weapon: object, distance: object, meters: float) -> bool:
    return (
        isinstance(weapon, str)
        and weapon.strip().casefold() in {"bow.hunting", "bow.compound"}
        and type(distance) in (float, int)
        and isfinite(distance)
        and distance > meters
    )


def evaluate(facts: Facts, rule: BowKill) -> dict | None:
    start = max(
        facts.at - rule.minutes * MINUTE,
        facts.session.connected_at,
        facts.session.joined_at or 0,
        facts.session_started_at or 0,
    )
    for kill in facts.kills:
        if start <= kill.created_at <= facts.at and qualifies(
            kill.weapon, kill.distance, rule.meters
        ):
            return {"kills": [kill.model_dump()], "window_start": start}
    return None
