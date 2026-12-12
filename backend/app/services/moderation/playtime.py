from dataclasses import dataclass

from app.models.player_data import PlayerPresence
from app.services.moderation.facts import MINUTE

YEAR_MS = 365 * 24 * 60 * MINUTE
WHITELIST_PLAYTIME_MS = 3 * 60 * MINUTE


@dataclass(frozen=True)
class LivePlaytime:
    started_at: int
    duration: int
    observed_at: int
    server_id: int

    def within_year(self, now: int) -> int:
        return max(0, self.started_at + self.duration - max(self.started_at, now - YEAR_MS))

    def matches(self, presence: PlayerPresence) -> bool:
        return (
            presence.status in ("online", "afk")
            and presence.active_since is not None
            and presence.active_since <= self.observed_at
            and presence.server_id in (None, self.server_id)
            and (presence.joined_at is None or self.started_at + MINUTE >= presence.joined_at)
        )


def check_live_playtime(
    details: dict, observed_at: int, presence: PlayerPresence | None = None
) -> tuple[LivePlaytime | None, str]:
    player, entity = details.get("player"), details.get("entity")
    if not isinstance(player, dict) or player.get("status") not in ("online", "afk"):
        return None, "RustApp не подтвердил онлайн игрока"
    if not isinstance(entity, dict):
        return None, "В /details отсутствует entity с таймером сессии"
    started_at = entity.get("connected_at")
    seconds = entity.get("seconds_connected")
    server = entity.get("server_id")
    if type(seconds) is not int or seconds < 0:
        return None, "В /details нет корректного seconds_connected"
    if type(started_at) is not int or not 0 < started_at <= observed_at:
        return None, "В /details нет корректного connected_at"
    if seconds * 1000 > observed_at - started_at + 5000:
        return None, "seconds_connected превышает время с connected_at более чем на 5 с"
    if type(server) is not int or server != player.get("server_id"):
        return None, "Сервер из entity не подтверждён профилем игрока"
    live = LivePlaytime(
        started_at, min(seconds * 1000, observed_at - started_at), observed_at, server
    )
    if presence is not None and not live.matches(presence):
        return None, "Сервер или время входа из /details не совпадает с текущей сессией"
    return live, ""


def live_playtime(details: dict, observed_at: int) -> LivePlaytime | None:
    return check_live_playtime(details, observed_at)[0]
