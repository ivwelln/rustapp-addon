"""P20: look for independent cheat bans in bounded Steam registration windows."""

from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from ipaddress import ip_address

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.rustapp.moderation import is_player
from app.crud.moderation import now_ms
from app.crud.telegram_access import authorized
from app.models import TelegramSubscription
from app.models.moderation import BatchNotice, RegistrationBatch
from app.services.moderation.evaluate import MANUAL_REG, REGISTRATION
from app.services.moderation.facts import is_cheat_reason

# Use the compact latest profiles, never scan the growing observations archive on each sync.
PROFILES = text("""
    SELECT steam_id,
           responses #>> '{details,payload,player,steam_data,signed_at}' AS details,
           responses #>> '{browse-full,payload,steam_data,signed_at}' AS overview,
           coalesce(responses #>> '{details,payload,player,ip_details,provider}',
                    responses #>> '{browse-full,payload,ip_details,provider}') AS provider
    FROM rustapp_player_data WHERE project_id=:project
""")
BANS = text("""
    SELECT b.steam_id, b.signed_at, b.payload->'computed_is_active' AS active,
           b.payload->>'reason' AS reason, b.payload->>'ban_ip' AS ip,
           b.payload->>'comment' AS comment, d.primary_pattern, d.verdict,
           d.matches->'P19'->'evidence'->>'batch_id' AS batch_id
    FROM rustapp_bans b LEFT JOIN moderation_decisions d
      ON d.project_id=b.project_id AND d.steam_id=b.steam_id AND d.external_id=b.ban_id
      AND d.state='confirmed'
    WHERE b.project_id=:project ORDER BY b.at DESC, b.ban_id DESC
""")


@dataclass
class Account:
    signed: int = 0
    provider: str = ""
    active: bool = False
    seed: bool = False
    ip: str = ""
    issued: str | None = None

    def date(self, value: object, now: int) -> None:
        raw = str(value)
        if len(raw) == 13 and raw.isascii() and raw.isdigit() and 1063324800000 <= int(raw) <= now:
            # Conflicting registration dates make this SteamID unusable, even on a later row.
            self.signed = int(raw) if self.signed in (0, int(raw)) else -1


async def accounts(db: AsyncSession, project: int) -> list[Account]:
    data: dict[str, Account] = {}
    now = now_ms()
    for row in await db.execute(PROFILES, {"project": project}):
        if not is_player(row.steam_id):
            continue
        player = data[row.steam_id] = Account(provider=(row.provider or "").strip().casefold())
        player.date(row.details, now)
        player.date(row.overview, now)
    for row in await db.execute(BANS, {"project": project}):
        if not is_player(row.steam_id):
            continue
        player = data.setdefault(row.steam_id, Account())
        player.date(row.signed_at, now)
        if row.active is not True:
            continue
        player.active = True
        if row.primary_pattern == MANUAL_REG and row.batch_id:
            player.issued = row.batch_id
        marker = (row.comment or "").split(" | ", 1)[0]
        if (
            player.seed
            or not is_cheat_reason(row.reason)
            or row.verdict in ("false_positive", "inconclusive")
            or row.primary_pattern in REGISTRATION | {MANUAL_REG}
            or (
                marker.startswith("rustapp-addon:")
                and (not row.primary_pattern or not marker.endswith(":" + row.primary_pattern))
            )
        ):
            continue
        player.seed = True
        try:
            ip = ip_address(row.ip)
            if not ip.is_unspecified:
                player.ip = str(getattr(ip, "ipv4_mapped", None) or ip)
        except ValueError:
            pass
    return sorted((p for p in data.values() if p.signed > 0), key=lambda p: p.signed)


def candidates(players: list[Account]) -> Iterator[tuple[int, int]]:
    seeds = [p for p in players if p.seed]
    times = [p.signed for p in seeds]
    start = 0
    while start + 2 < len(times):
        end = bisect_right(times, times[start] + 60_000, lo=start)
        if end - start >= 3 and len({p.ip for p in seeds[start:end] if p.ip}) >= 2:
            yield times[start] // 1000, times[end - 1] // 1000
            start = end
        else:
            start += 1


def summary(batch: RegistrationBatch, players: list[Account], times: list[int]) -> dict:
    group = players[
        bisect_left(times, batch.start_s * 1000) : bisect_left(times, (batch.end_s + 1) * 1000)
    ]
    seeds = [p for p in group if p.seed]
    return {
        "total": len(group),
        "seeds": len(seeds),
        "clear": sum(not p.active for p in group),
        "ips": len({p.ip for p in seeds if p.ip}),
        "providers": len({p.provider for p in seeds if p.provider}),
        "issued": sum(p.issued == str(batch.id) for p in group),
    }


async def lock_batches(db: AsyncSession, project: int) -> None:
    await db.execute(select(func.pg_advisory_xact_lock(912_439, project)))


async def scan(db: AsyncSession, project: int) -> None:
    players = await accounts(db, project)
    times = [p.signed for p in players]
    await lock_batches(db, project)
    batches = list(
        await db.scalars(
            select(RegistrationBatch)
            .where(
                RegistrationBatch.project_id == project,
            )
            .with_for_update()
        )
    )
    detected = set(candidates(players))
    for batch in batches:
        if batch.mode == "suggested" and (batch.start_s, batch.end_s) not in detected:
            batch.mode = "expired"
        if batch.mode not in ("expired", "ignored"):
            batch.stats = summary(batch, players, times)
    for start, end in sorted(detected):
        if any(b.mode != "expired" and start <= b.end_s and b.start_s <= end for b in batches):
            continue
        batch = RegistrationBatch(project_id=project, start_s=start, end_s=end, mode="suggested")
        db.add(batch)
        await db.flush()
        batch.stats = summary(batch, players, times)
        chats = await db.scalars(
            select(TelegramSubscription.chat_id)
            .where(authorized(project, TelegramSubscription.chat_id, "batches"))
            .with_for_update()
        )
        db.add_all(BatchNotice(batch_id=batch.id, chat_id=chat) for chat in chats)
        batches.append(batch)
