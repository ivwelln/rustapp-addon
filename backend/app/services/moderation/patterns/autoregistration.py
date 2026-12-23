"""P18: fixed Steam registration dates, independent of P01 and its tolerance."""

from datetime import datetime, timedelta, timezone

from app.services.moderation.facts import Facts

MSK = timezone(timedelta(hours=3), "MSK")
START_MS = int(datetime(2019, 2, 6, tzinfo=MSK).timestamp()) * 1000
END_EXCLUSIVE_MS = int(datetime(2019, 2, 11, tzinfo=MSK).timestamp()) * 1000


def matches(signed_at: object) -> bool:
    return type(signed_at) is int and START_MS <= signed_at < END_EXCLUSIVE_MS


def evaluate(facts: Facts) -> dict | None:
    if matches(facts.signed_at):
        return {"signed_at": facts.signed_at}
    return None


def describe(signed_at: int) -> str:
    registered = datetime.fromtimestamp(signed_at // 1000, MSK)
    return (
        f"Признак авторега: регистрация Steam {registered:%d.%m.%Y %H:%M:%S} МСК "
        "в период 06–10.02.2019 включительно"
    )
