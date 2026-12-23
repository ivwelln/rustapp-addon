"""P19: stored seconds are inclusive; Steam timestamps are in milliseconds."""

from datetime import datetime

from app.services.moderation.facts import BatchRule
from app.services.moderation.patterns.autoregistration import MSK


def period(start_s: int, end_s: int) -> str:
    start, end = datetime.fromtimestamp(start_s, MSK), datetime.fromtimestamp(end_s, MSK)
    return f"{start:%d.%m.%Y %H:%M:%S} — {end:%d.%m.%Y %H:%M:%S} МСК"


def evaluate(signed_at: int | None, rule: BatchRule) -> dict | None:
    if type(signed_at) is not int or rule.action == "off":
        return None
    for window in rule.windows:
        if window.start_s <= signed_at // 1000 <= window.end_s:
            action = window.mode
            if rule.action == "observe":
                action = rule.action
            return {
                "settings": {"action": action, "version": rule.version},
                "evidence": {"signed_at": signed_at, **window.model_dump()},
            }
    return None
