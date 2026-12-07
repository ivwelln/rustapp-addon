from app.services.moderation.facts import Distance, Facts, distinct, recent_ranged_kills


def evaluate(facts: Facts, rule: Distance) -> dict | None:
    kills = [
        kill
        for kill in recent_ranged_kills(facts, rule.minutes)
        if kill.head and kill.distance is not None and kill.distance >= rule.meters
    ]
    return distinct(kills, rule.victims)
