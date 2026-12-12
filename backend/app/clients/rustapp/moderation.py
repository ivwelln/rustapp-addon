from pydantic import BaseModel, ConfigDict, Field

from app.clients.rustapp.client import RustAppClient
from app.clients.rustapp.exceptions import RustAppResponseError
from app.services.moderation.facts import CheatReport, Kill, is_cheat_reason


class Profile(BaseModel):
    model_config = ConfigDict(strict=True)
    steam_id: str
    project_id: int
    created_at: int = Field(gt=0)
    server_id: int | None = None
    status: str | None = None
    last_no_license: bool | None = None
    ip: str | None = Field(default=None, repr=False)
    steam: dict | None = None
    steam_data: dict | None = None
    ip_details: dict | None = None

    @property
    def signed_at(self) -> int | None:
        value = (self.steam_data or {}).get("signed_at")
        return value if type(value) is int and value > 0 else None

    @property
    def private_without_date(self) -> bool:
        return (
            (self.steam or {}).get("profile_private") is True
            and self.steam_data is not None
            and self.steam_data.get("visible") is False
            and self.steam_data.get("signed_at") is None
        )

    @property
    def network(self) -> tuple[str, str, str] | None:
        details = self.ip_details or {}
        provider, country, city = (
            details.get("provider"),
            details.get("country_code") or details.get("country_name"),
            details.get("city"),
        )
        if all(isinstance(value, str) and value.strip() for value in (provider, country, city)):
            return provider.strip(), country.strip(), city.strip()
        return None


def is_player(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 17
        and value.startswith("7656")
        and value.isascii()
        and value.isdigit()
    )


def parse_kill(row: dict, sid: str) -> Kill | None:
    victim = (row.get("target") or {}).get("steam_id")
    if (
        (row.get("initiator") or {}).get("steam_id") != sid
        or not is_player(victim)
        or victim == sid
    ):
        return None
    hits = row.get("hit_history")
    damaging = []
    for hit in hits if isinstance(hits, list) else ():
        if not isinstance(hit, dict):
            damaging = []
            break
        if hit.get("attacker_steam_id") == sid and hit.get("target_steam_id") == victim:
            if not all(type(hit.get(key)) in (int, float) for key in ("hp_old", "hp_new")):
                damaging = []
                break
            if hit["hp_old"] > hit["hp_new"]:
                damaging.append(hit)
    only_head = all(hit.get("bone") == "head" for hit in damaging)
    return Kill(
        id=row["id"],
        created_at=row["created_at"],
        victim=victim,
        weapon=row.get("weapon") or "",
        head=row.get("kill_bone") == "head",
        distance=row.get("distance"),
        head_hits_only=len(damaging) if only_head else 0,
        distinct_head_hits_only=len(
            {hit["time"] for hit in damaging if type(hit.get("time")) in (int, float)}
        )
        if only_head
        else 0,
    )


def parse_cheat_report(row: dict, sid: str, server: int) -> CheatReport | None:
    reason, at, report_id = row.get("reason"), row.get("created_at"), row.get("id")
    if (
        row.get("server_id") != server
        or row.get("target_steam_id") != sid
        or not is_cheat_reason(reason)
        or type(at) is not int
        or type(report_id) is not int
    ):
        return None
    initiator = row.get("initiator")
    author = row.get("initiator_steam_id") or (
        initiator.get("steam_id") if isinstance(initiator, dict) else None
    )
    if author == sid:
        return None
    return CheatReport(
        id=report_id, at=at, reason=reason, author=author if is_player(author) else None
    )


async def read(
    client: RustAppClient, path: str, *, extensions: dict[str, object] | None = None, **params
) -> dict:
    async with client.checked_get(path, params=params, extensions=extensions) as response:
        data = response.json()
        if not isinstance(data, dict):
            raise RustAppResponseError("Неожиданный формат ответа панели")
        issue = response_issue(path, data, params)
        if issue:
            await client.alert(response.request, f"HTTP {response.status_code} · {issue}")
        return data


def response_issue(path: str, data: dict, params: dict) -> str | None:
    # Report incomplete responses without changing the caller's retry or safety checks.
    if data.get("error"):
        return "RustApp вернул ошибку в JSON"
    if path.endswith("/details"):
        player = data.get("player")
        if not isinstance(player, dict):
            return "Профиль не содержит player"
        if player.get("status") == "online":
            entity = data.get("entity")
            seconds = entity.get("seconds_connected") if isinstance(entity, dict) else None
            if type(seconds) is not int or seconds < 0:
                return "Нет корректного seconds_connected"
            if type(entity.get("connected_at")) is not int:
                return "Нет корректного connected_at"
        try:
            Profile.model_validate(player)
        except ValueError:
            return "Некорректный профиль игрока"
    elif path.endswith(("/kill-feed", "/reports", "/ip-history", "/ban/browse")):
        if data.get("page") != params.get("page", 0) or not isinstance(data.get("results"), list):
            return "Некорректная страница результатов"
    elif path.endswith("/checks"):
        if type(data.get("total")) is not int or data["total"] < 0:
            return "Нет числа проверок"
    elif path.endswith("/stats"):
        playtime = data.get("playTime")
        if not isinstance(playtime, dict) or not isinstance(playtime.get("stats"), dict):
            return "Нет разбивки игрового времени"
    return None


def results(payload: dict, *, page: int = 0) -> list[dict]:
    if payload.get("page") != page or not isinstance(payload.get("results"), list):
        raise RustAppResponseError("Неожиданная страница RustApp")
    return payload["results"]
