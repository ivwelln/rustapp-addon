from app.services.moderation.facts import (
    MINUTE,
    Facts,
    HeadHits,
    distinct,
    recent_kills,
    recent_reports,
)


def evaluate(facts: Facts, rule: HeadHits) -> dict | None:
    start = max(
        facts.at - rule.minutes * MINUTE, facts.session.joined_at or facts.session.connected_at
    )
    reports = recent_reports(facts, start)
    if not reports:
        return None
    kills = [
        kill
        for kill in recent_kills(facts, rule.minutes)
        if kill.created_at >= start
        and kill.firearm
        and kill.head
        and kill.head_hits_only >= rule.hits
    ]
    if evidence := distinct(kills, rule.victims):
        return {**evidence, "reports": [report.model_dump() for report in reports]}
