from app.services.moderation.facts import Facts, HeadshotPair, distinct, recent_ranged_kills


def evaluate(facts: Facts, rule: HeadshotPair) -> dict | None:
    kills = [
        kill
        for kill in recent_ranged_kills(facts, rule.minutes)
        if kill.head
        and kill.distance is not None
        and kill.distance >= rule.meters
        and kill.distinct_head_hits_only >= rule.hits
    ]
    return distinct(kills, rule.victims)
