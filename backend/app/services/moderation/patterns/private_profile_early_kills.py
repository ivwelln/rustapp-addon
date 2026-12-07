from app.services.moderation.facts import MINUTE, Facts, Series, distinct, recent_ranged_kills


def evaluate(facts: Facts, rule: Series) -> dict | None:
    start = facts.session.joined_at
    if facts.private_without_date and facts.first_join and start is not None:
        if start <= facts.at < start + rule.minutes * MINUTE:
            kills = [
                kill
                for kill in recent_ranged_kills(facts, rule.minutes)
                if kill.created_at >= start
            ]
            if evidence := distinct(kills, rule.victims):
                return {**evidence, "joined_at": start, "private_without_date": True}
