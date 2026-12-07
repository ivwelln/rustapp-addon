from app.clients.rustapp.client import RustAppClient
from app.clients.rustapp.exceptions import RustAppResponseError
from app.clients.rustapp.moderation import is_player, read, results
from app.models import CollectionJob
from app.services.moderation.weapons import is_ranged_weapon

PAGE_LIMIT = 25


MAX_BAN_FEED_PAGES = 12


async def pvp_counts(
    client: RustAppClient,
    project: int,
    server: int,
    sid: str,
    start: int,
    end: int,
    *,
    expected_kills: set[int],
) -> tuple[int, int]:
    kills = deaths = 0
    seen: set[int] = set()
    observed_kills: set[int] = set()
    previous_at = None
    for page in range(MAX_BAN_FEED_PAGES):
        payload = await read(
            client,
            f"/players/{sid}/kill-feed",
            page=page,
            limit=PAGE_LIMIT,
            time_from=start,
            time_to=end,
        )
        rows = results(payload, page=page)
        limit = payload.get("limit", PAGE_LIMIT)
        total = payload.get("total")
        if (
            type(limit) is not int
            or not 1 <= limit <= PAGE_LIMIT
            or len(rows) > limit
            or (total is not None and (type(total) is not int or total < len(seen) + len(rows)))
        ):
            raise RustAppResponseError("Некорректный размер боевой ленты")
        for row in rows:
            if not isinstance(row, dict):
                raise RustAppResponseError("Некорректное событие боевой ленты")
            event, at = row.get("id"), row.get("created_at")
            if (
                type(event) is not int
                or event in seen
                or type(at) is not int
                or (previous_at is not None and at > previous_at)
                or row.get("project_id") != project
                or type(row.get("server_id")) is not int
            ):
                raise RustAppResponseError("Не подтверждён порядок или источник боевой ленты")
            seen.add(event)
            previous_at = at
            # Some RustApp pages include events outside the requested bounds.
            if not start <= at <= end or row["server_id"] != server:
                continue
            initiator, target = row.get("initiator"), row.get("target")
            if any(
                actor is not None and not isinstance(actor, dict) for actor in (initiator, target)
            ):
                raise RustAppResponseError("Некорректный участник боевого события")
            attacker = (initiator or {}).get("steam_id")
            victim = (target or {}).get("steam_id")
            if is_player(attacker) and is_player(victim) and attacker != victim:
                if attacker == sid and is_ranged_weapon(row.get("weapon")):
                    kills += 1
                    observed_kills.add(event)
                # Keeping all PvP deaths makes the pre-ban check no easier to pass.
                deaths += victim == sid
        if total is not None and len(rows) < limit and len(seen) != total:
            raise RustAppResponseError("В боевой ленте пропущены события")
        if len(rows) < limit or total == len(seen) or (
            previous_at is not None and previous_at < start
        ):
            if not expected_kills or not expected_kills <= observed_kills:
                raise RustAppResponseError("Боевая лента не содержит убийств из доказательств")
            return kills, deaths
    raise RustAppResponseError("Не подтверждено полное покрытие боевого окна")


def update_coverage(
    job: CollectionJob, payload: dict, rows: list[dict], *, start: int, end: int
) -> None:
    limit = payload.get("limit", PAGE_LIMIT)
    if type(limit) is not int or not 1 <= limit <= PAGE_LIMIT:
        return
    total = payload.get("total", len(rows))
    if type(total) is not int or total < len(rows) or len(rows) > limit:
        return
    timestamps = [row.get("created_at") for row in rows]
    if any(type(at) is not int or not start <= at <= end for at in timestamps):
        return
    if timestamps != sorted(timestamps, reverse=True):
        return
    # Events tied at the oldest timestamp can spill onto the next page.
    page_start = (
        timestamps[-1] + 1 if timestamps and (len(rows) == limit or total > len(rows)) else start
    )
    if not timestamps and total:
        return
    if job.kill_feed_covered_through is not None and end <= job.kill_feed_covered_through:
        return
    if page_start > end:
        return
    if job.kill_feed_covered_from is not None and job.kill_feed_covered_through is not None:
        if page_start <= job.kill_feed_covered_through + 1:
            page_start = min(page_start, job.kill_feed_covered_from)
    job.kill_feed_covered_from = page_start
    job.kill_feed_covered_through = end
