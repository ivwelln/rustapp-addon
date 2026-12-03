from app.services.moderation.facts import Facts, RapidKills, distinct, recent_kills


def evaluate(facts: Facts, rule: RapidKills) -> dict | None:
    kills = [kill for kill in recent_kills(facts, rule.minutes) if kill.firearm_or_pistol]
    heads = {kill.victim for kill in kills if kill.head}
    distant = {
        kill.victim for kill in kills if kill.distance is not None and kill.distance >= rule.meters
    }
    if len(heads) >= rule.head_victims and len(distant) >= rule.distant_victims:
        if evidence := distinct(kills, rule.victims):
            return {**evidence, "head_victims": len(heads), "distant_victims": len(distant)}
    return None
