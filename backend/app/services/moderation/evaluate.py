from app.services.moderation.facts import P01_TRIAL_SECONDS, Facts, Patterns
from app.services.moderation.patterns import (
    autoregistration,
    batches,
    bow_kill,
    first_hour_kills,
    headshot_kill_ratio,
    headshot_pair,
    long_range_headshot_kills,
    private_profile_after_ban,
    private_profile_early_kills,
    private_profile_location,
    rapid_kills,
    recent_registration_match,
    repeated_head_hits,
    research_headshots,
    steam_registration_match,
    victim_reports,
)
from app.services.moderation.weapons import is_ranged_weapon

KILL_PATTERNS = frozenset(
    {"P03", "P05", "P06", "P07", "P09", "P10", "P11", "P12", "P13", "P14", "P15", "P16", "P17"}
)

REGISTRATION = frozenset({"P01", "P02", "P18", "P19"})
MANUAL_KD = "KD"
MANUAL_REG = "REG"
MANUAL = (MANUAL_KD, MANUAL_REG)
KD_COMMENT = "Заблокирован по оповещению"

# Prefer the specific registration window over a less specific P01/P02 match.
PRIORITY = (
    "P18", "P19", "P02", "P06", "P05", "P03", "P07", "P04", "P09", "P10",
    "P11", "P12", "P13", "P14", "P15", "P16", "P17", "P01",
)


def has_ranged_evidence(code: str, match: dict) -> bool:
    if code not in KILL_PATTERNS:
        return True
    evidence = match.get("evidence")
    kills = evidence.get("kills") if isinstance(evidence, dict) else None
    return isinstance(kills, list) and bool(kills) and all(
        isinstance(kill, dict) and is_ranged_weapon(kill.get("weapon")) for kill in kills
    )


def current_match(code: str, match: dict, rules: Patterns) -> bool:
    evidence = match["evidence"]
    if code == "P19":
        return batches.evaluate(evidence.get("signed_at"), rules.P19) == {
            "settings": match["settings"], "evidence": evidence,
        }
    return (
        not (code == "P01" and "trial_seconds" in evidence)
        and match["settings"] == getattr(rules, code).model_dump()
        and has_ranged_evidence(code, match)
        and (code != "P18" or autoregistration.matches(evidence.get("signed_at")))
        and (code != "P17" or all(
            bow_kill.qualifies(kill.get("weapon"), kill.get("distance"), rules.P17.meters)
            for kill in evidence["kills"]
        ))
        and (code not in {"P06", "P07"} or bool(evidence.get("reports")))
        and (code != "P07" or "window_start" in evidence)
    )


def evaluate(facts: Facts, rules: Patterns, *, entry: bool) -> dict:
    if facts.session.is_license is not False:
        return {}
    if entry:
        registration = (
            steam_registration_match.evaluate(facts, rules.P01) if facts.first_join else None
        )
        candidates = {
            "P18": autoregistration.evaluate(facts),
            "P01": registration,
            "P02": recent_registration_match.evaluate(registration, rules.P02)
            if rules.P01.action != "off"
            else None,
            "P04": private_profile_after_ban.evaluate(facts, rules.P04),
        }
    else:
        candidates = {
            "P03": private_profile_early_kills.evaluate(facts, rules.P03),
            "P05": long_range_headshot_kills.evaluate(facts, rules.P05),
            "P06": repeated_head_hits.evaluate(facts, rules.P06),
            "P07": headshot_kill_ratio.evaluate(facts, rules.P07),
            "P09": first_hour_kills.evaluate(facts, rules.P09),
            "P10": headshot_pair.evaluate(facts, rules.P10),
            "P11": victim_reports.evaluate(facts, rules.P11),
            "P12": rapid_kills.evaluate(facts, rules.P12),
            "P13": private_profile_location.evaluate(facts, rules.P13),
            "P14": research_headshots.evaluate_series(facts, rules.P14),
            "P15": research_headshots.evaluate_ratio(facts, rules.P15),
            "P16": research_headshots.evaluate_distance(facts, rules.P16),
            "P17": bow_kill.evaluate(facts, rules.P17),
        }
    results = {}
    for code, evidence in candidates.items():
        rule = getattr(rules, code)
        if evidence and rule.action != "off":
            results[code] = {"at": facts.at, "settings": rule.model_dump(), "evidence": evidence}
    if entry and (batch := batches.evaluate(facts.signed_at, rules.P19)):
        results["P19"] = {"at": facts.at, **batch}
    # Shadow evidence never goes through P02 or displaces a real match on the next poll.
    if (
        entry and facts.first_join and rules.P01.action != "off"
        and "P01" not in results and rules.P01.tolerance_seconds < P01_TRIAL_SECONDS
    ):
        trial = rules.P01.model_copy(
            update={"action": "observe", "tolerance_seconds": P01_TRIAL_SECONDS}
        )
        if extra := steam_registration_match.evaluate(facts, trial):
            results["P01"] = {
                "at": facts.at,
                "settings": trial.model_dump(),
                "evidence": {**extra, "trial_seconds": P01_TRIAL_SECONDS},
            }
    return results


def outcome(matches: dict) -> tuple[str, str]:
    for action in ("ban", "review", "observe"):
        for code in PRIORITY:
            if code not in matches:
                continue
            configured = matches[code]["settings"]["action"]
            if code in REGISTRATION and configured == "ban":
                configured = "review"
            if configured == action:
                return code, action
    raise ValueError("Нет срабатываний")


def describe(code: str, match: dict, *, reference_ban_id: int | None = None) -> str:
    if code in MANUAL:
        return KD_COMMENT
    data = match["evidence"]
    config = match["settings"]
    reports = data.get("reports", [])
    report_note = f". Репортов за чит: {len(reports)}" if reports else ""
    if code == "P19":
        window = batches.period(data["start_s"], data["end_s"])
        return f"Возможный авторег: регистрация Steam в интервале №{data['batch_id']} · {window}"
    if code == "P18":
        return autoregistration.describe(data["signed_at"])
    if code == "P02":
        prior = next(
            (ban for ban in data["bans"] if ban["id"] == reference_ban_id), data["bans"][0]
        )
        gap = abs(data["signed_at"] - prior["signed_at"]) / 1000
        return f"Регистрация Steam в пределах {gap:g} с от аккаунта недавнего бана №{prior['id']}"
    if code == "P04":
        return (
            f"Закрытый профиль без даты Steam. Подключение в течение {config['minutes']} мин "
            f"после бана №{reference_ban_id or data['prior_bans'][-1]}"
        )
    if code == "P07":
        return (
            f"{data['heads']} из {data['total']} убийств в голову с {config['meters']:g} м "
            f"за {config['minutes']} мин{report_note}"
        )
    if code == "P15":
        return (
            f"{data['repeated_kills']} из {data['total']} убийств за {config['minutes']} мин "
            f"с повторными попаданиями только в голову "
            f"({data['repeated_kills'] / data['total']:.1%})"
        )
    count = len({kill["victim"] for kill in data["kills"]})
    if code == "P03":
        return (
            f"Закрытый профиль без даты Steam. Разных жертв за первые "
            f"{config['minutes']} мин: {count}"
        )
    if code == "P05":
        return (
            f"За {config['minutes']} мин убито в голову {count} разных жертв "
            f"с дистанции от {config['meters']:g} м"
        )
    if code == "P06":
        return (
            f"За {config['minutes']} мин у {count} жертв по {config['hits']} "
            f"или больше попаданий только в голову{report_note}"
        )
    if code == "P09":
        return (
            f"Разных жертв за {config['minutes']} мин: {count}. "
            f"Первые {config['age_minutes']} мин на проекте"
        )
    if code == "P10":
        return (
            f"{count} разных жертв с {config['meters']:g} м за {config['minutes']} мин. "
            f"По каждой от {config['hits']} попаданий с уроном только в голову"
        )
    if code == "P11":
        return (
            f"{count} жертв пожаловались на чит в течение {config['report_minutes']} мин "
            "после своей смерти"
        )
    if code == "P12":
        return (
            f"{count} разных жертв за {config['minutes']} мин. В голову: {data['head_victims']}. "
            f"С {config['meters']:g} м: {data['distant_victims']}"
        )
    if code == "P14":
        return (
            f"{count} разных жертв за {config['minutes']} мин. "
            f"По каждой минимум {config['hits']} раздельных попадания только в голову"
        )
    if code == "P17":
        kill = data["kills"][0]
        return f"Убийство из лука ({kill['weapon']}) с дистанции {kill['distance']} м"
    if code == "P16":
        return (
            f"{count} разных жертв в голову с {config['meters']:g} м за {config['minutes']} мин. "
            f"У {data['repeated_victims']} жертв повторные попадания только в голову"
        )
    if code == "P13":
        location = ", ".join(data["network"])
        if data["variant"] == "whitelisted_victim":
            reason = f"убита жертва из белого списка за первые {config['whitelisted_minutes']} мин"
        else:
            reason = f"{count} разных жертв за первые {config['minutes']} мин"
        return f"{location}. Закрытый Steam без даты регистрации, {reason}"
    raise ValueError("У паттерна нет самостоятельного действия блокировки")
