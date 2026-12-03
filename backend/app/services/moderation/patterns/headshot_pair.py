from app.services.moderation.facts import Facts, HeadshotPair, distinct, recent_kills


def evaluate(facts: Facts, rule: HeadshotPair) -> dict | None:
    kills = [
        kill
        for kill in recent_kills(facts, rule.minutes)
        if kill.firearm_or_pistol
        and kill.head
        and kill.distance is not None
        and kill.distance >= rule.meters
        and kill.distinct_head_hits_only >= rule.hits
    ]
    return distinct(kills, rule.victims)
