from app.services.moderation.facts import (
    MINUTE,
    Facts,
    VictimReports,
    recent_ranged_kills,
    recent_reports,
)


def evaluate(facts: Facts, rule: VictimReports) -> dict | None:
    started = facts.session_started_at
    if started is None or not 0 <= facts.at - started < rule.session_minutes * MINUTE:
        return None
    window_start = max(started, facts.at - rule.minutes * MINUTE)
    kills = recent_ranged_kills(facts, rule.minutes)
    pairs = {}
    for report in recent_reports(facts, window_start):
        if not report.author or report.author in pairs:
            continue
        kill = max(
            (
                kill
                for kill in kills
                if kill.victim == report.author
                and max(window_start, report.at - rule.report_minutes * MINUTE)
                <= kill.created_at
                <= report.at
            ),
            key=lambda kill: kill.created_at,
            default=None,
        )
        if kill is not None:
            pairs[report.author] = (kill, report)
    if len(pairs) >= rule.victims:
        return {
            "session_started_at": started,
            "kills": [kill.model_dump() for kill, _ in pairs.values()],
            "reports": [
                {**report.model_dump(), "kill_id": kill.id, "delay_ms": report.at - kill.created_at}
                for kill, report in pairs.values()
            ],
        }
    return None
