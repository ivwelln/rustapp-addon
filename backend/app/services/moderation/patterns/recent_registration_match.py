from calendar import monthrange
from datetime import UTC, datetime

from app.services.moderation.facts import MINUTE, RecentBan


def deadline(at: int, rule: RecentBan) -> int:
    if rule.minutes is not None:
        return at + rule.minutes * MINUTE
    start = datetime.fromtimestamp(at // 1000, UTC)
    year, month = divmod(start.month - 1 + rule.months, 12)
    year += start.year
    month += 1
    end = start.replace(year=year, month=month, day=min(start.day, monthrange(year, month)[1]))
    return int(end.timestamp()) * 1000 + at % 1000


def evaluate(registration: dict | None, rule: RecentBan) -> dict | None:
    if registration:
        bans = [
            ban
            for ban in registration["bans"]
            if ban["at"] < registration["first_seen"] <= deadline(ban["at"], rule)
        ]
        if bans:
            return {**registration, "bans": bans}
