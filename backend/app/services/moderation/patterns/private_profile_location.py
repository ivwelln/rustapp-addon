from app.services.moderation.facts import (
    MINUTE,
    Facts,
    PrivateProfileKills,
    distinct,
    recent_ranged_kills,
)


def matches_network(network: tuple[str, str, str] | None, rule: PrivateProfileKills) -> bool:
    if network is None:
        return False
    provider, country, city = (value.casefold() for value in network)
    countries = {rule.country_code.casefold()}
    if "ru" in countries:
        countries.add("russia")
    return (
        provider == rule.provider.casefold()
        and country in countries
        and city == rule.city.casefold()
    )


def evaluate(facts: Facts, rule: PrivateProfileKills) -> dict | None:
    start = facts.session.joined_at or facts.session_started_at
    if start is None or not facts.private_without_date or not matches_network(facts.network, rule):
        return None
    kills = recent_ranged_kills(facts, max(rule.minutes, rule.whitelisted_minutes))
    protected = [
        kill
        for kill in kills
        if kill.id in facts.whitelisted_online_kills
        and start <= kill.created_at <= facts.at
        and kill.created_at - start < rule.whitelisted_minutes * MINUTE
    ]
    early = [
        kill
        for kill in kills
        if start <= kill.created_at <= facts.at and kill.created_at - start < rule.minutes * MINUTE
    ]
    variant = "whitelisted_victim" if protected else "distinct_victims"
    evidence = distinct(protected, 1) if protected else distinct(early, rule.victims)
    if evidence:
        return {
            **evidence,
            "variant": variant,
            "network": facts.network,
            "joined_at": start,
            "private_without_date": True,
        }
    return None
