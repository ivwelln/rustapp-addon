from dataclasses import dataclass
from ipaddress import ip_address
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.moderation.weapons import is_ranged_weapon

MINUTE = 60_000
P01_TRIAL_SECONDS = 120
MAX_P01_SECONDS = 3 * 24 * 60 * 60


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    action: Literal["off", "observe", "review", "ban"] = "ban"
    version: int = Field(default=1, ge=1)


class RegistrationAlert(Rule):
    action: Literal["off", "observe", "review"] = "review"

    @field_validator("action", mode="before")
    @classmethod
    def no_autoban(cls, value):
        # Legacy deployments may explicitly configure action=ban.
        return "review" if value == "ban" else value


class Registration(RegistrationAlert):
    action: Literal["off", "observe", "review"] = "observe"
    tolerance_seconds: int = Field(default=60, ge=0, le=MAX_P01_SECONDS)


class BatchWindow(BaseModel, frozen=True):
    batch_id: int
    revision: int
    start_s: int
    end_s: int
    mode: Literal["observe", "review"]


class BatchRule(RegistrationAlert):
    windows: tuple[BatchWindow, ...] = ()


class RecentBan(RegistrationAlert):
    version: int = Field(default=2, ge=1)
    months: int = Field(default=1, ge=1, le=12)
    minutes: int | None = Field(default=None, gt=0)


class Series(Rule):
    version: int = Field(default=2, ge=1)
    victims: int = Field(default=3, gt=0)
    minutes: int = Field(default=30, gt=0)


class EarlyKills(Series):
    minutes: int = Field(default=10, gt=0)


class AfterBan(Rule):
    minutes: int = Field(default=15, gt=0)


class Distance(Series):
    meters: float = Field(default=50, ge=0)


class BowKill(Rule):
    meters: float = Field(default=50, ge=0)
    minutes: int = Field(default=30, gt=0)


class HeadHits(Series):
    version: int = Field(default=3, ge=1)
    hits: int = Field(default=2, ge=1)


class Ratio(Rule):
    version: int = Field(default=4, ge=1)
    minutes: int = Field(default=30, gt=0)
    kills: int = Field(default=5, gt=0)
    meters: float = Field(default=20, ge=0)
    percent: int = Field(default=80, ge=1, le=100)


class FirstHour(Series):
    version: int = Field(default=3, ge=1)
    victims: int = Field(default=4, gt=0)
    age_minutes: int = Field(default=60, gt=0)


class HeadshotPair(Distance):
    victims: int = Field(default=2, gt=0)
    minutes: int = Field(default=5, gt=0)
    meters: float = Field(default=10, ge=0)
    hits: int = Field(default=3, ge=1)


class VictimReports(Series):
    victims: int = Field(default=2, gt=0)
    report_minutes: int = Field(default=5, gt=0)
    session_minutes: int = Field(default=60, gt=0)


class RapidKills(Distance):
    victims: int = Field(default=4, gt=0)
    minutes: int = Field(default=10, gt=0)
    head_victims: int = Field(default=2, gt=0)
    distant_victims: int = Field(default=2, gt=0)


class PrivateProfileKills(EarlyKills):
    whitelisted_minutes: int = Field(default=5, gt=0)
    provider: str = "PJSC Rostelecom"
    country_code: str = "RU"
    city: str = "Tambov"


class RepeatedHeadshotSeries(Rule):
    minutes: int = Field(default=10, gt=0)
    victims: int = Field(default=2, ge=2)
    hits: int = Field(default=2, ge=2)


class RepeatedHeadshotRatio(RepeatedHeadshotSeries):
    minutes: int = Field(default=30, gt=0)
    kills: int = Field(default=10, ge=2)
    percent: int = Field(default=15, ge=1, le=100)


class LongRangeHeadshotSeries(RepeatedHeadshotSeries):
    minutes: int = Field(default=30, gt=0)
    victims: int = Field(default=3, ge=3)
    meters: float = Field(default=50, ge=0)
    repeated_victims: int = Field(default=2, ge=2)

    @model_validator(mode="after")
    def validate_victims(self):
        if self.repeated_victims > self.victims:
            raise ValueError("repeated_victims must not exceed victims")
        return self


class Patterns(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    P01: Registration = Registration()
    P02: RecentBan = RecentBan()
    P03: EarlyKills = EarlyKills()
    P04: AfterBan = AfterBan()
    P05: Distance = Distance()
    P06: HeadHits = HeadHits()
    P07: Ratio = Ratio()
    P09: FirstHour = FirstHour()
    P10: HeadshotPair = HeadshotPair()
    P11: VictimReports = VictimReports()
    P12: RapidKills = RapidKills()
    P13: PrivateProfileKills = PrivateProfileKills()
    P14: RepeatedHeadshotSeries = RepeatedHeadshotSeries()
    P15: RepeatedHeadshotRatio = RepeatedHeadshotRatio()
    P16: LongRangeHeadshotSeries = LongRangeHeadshotSeries()
    P17: BowKill = BowKill()
    P18: RegistrationAlert = RegistrationAlert()
    P19: BatchRule = BatchRule()


class Kill(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)
    id: int
    created_at: int
    victim: str
    weapon: str
    head: bool
    distance: float | None
    head_hits_only: int
    distinct_head_hits_only: int = 0

    @property
    def ranged(self) -> bool:
        return is_ranged_weapon(self.weapon)


class Session(BaseModel):
    model_config = ConfigDict(strict=True)
    project_id: int
    steam_id: str
    server_id: int
    connected_at: int
    joined_at: int | None = None
    disconnected_at: int | None = None
    is_license: bool | None = None
    ip: str | None = Field(default=None, repr=False)

    @property
    def ban_ip(self) -> str | None:
        if not self.ip:
            return None
        try:
            return str(ip_address(self.ip))
        except ValueError:
            return None

    @model_validator(mode="after")
    def check_times(self):
        if self.joined_at is not None and self.joined_at < self.connected_at:
            # Some historical panel records contain a stale joined_at from an earlier session.
            self.joined_at = None
        return self


@dataclass(frozen=True)
class Ban:
    id: int
    steam_id: str
    at: int
    signed_at: int | None
    server_id: int | None
    pirated: bool


class CheatReport(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)
    id: int
    at: int
    reason: str
    author: str | None = None


def is_cheat_reason(value: object) -> bool:
    return isinstance(value, str) and value.strip().casefold() in {"чит", "cheat"}


@dataclass(frozen=True)
class Facts:
    player: str
    session: Session
    first_seen: int
    first_join: bool
    signed_at: int | None
    private_without_date: bool
    at: int
    kills: tuple[Kill, ...]
    bans: tuple[Ban, ...]
    connection_observed: bool = True
    kill_feed_covered_from: int | None = None
    reports: tuple[CheatReport, ...] = ()
    session_started_at: int | None = None
    network: tuple[str, str, str] | None = None
    whitelisted_online_kills: frozenset[int] = frozenset()


def recent_ranged_kills(facts: Facts, minutes: int) -> list[Kill]:
    return [
        kill
        for kill in facts.kills
        if kill.ranged and facts.at - minutes * MINUTE <= kill.created_at <= facts.at
    ]


def recent_reports(facts: Facts, start: int) -> list[CheatReport]:
    return [report for report in facts.reports if start <= report.at <= facts.at]


def distinct(kills: list[Kill], minimum: int) -> dict | None:
    if len({kill.victim for kill in kills}) >= minimum:
        return {"kills": [kill.model_dump() for kill in kills]}
    return None
