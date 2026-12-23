import logging
from collections.abc import Iterable
from time import time_ns

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.crud.moderation_control import autoban_enabled
from app.crud.player_data import save_response
from app.models.moderation import CollectionJob, CombatKill, Decision, Observation, ReferenceBan
from app.models.player import Player
from app.models.player_data import PlayerPresence, PlayerReport
from app.services.moderation.evaluate import (
    MANUAL_REG,
    REGISTRATION,
    current_match,
    describe,
    outcome,
)
from app.services.moderation.facts import MINUTE, P01_TRIAL_SECONDS, Ban, Kill, Patterns, Session

logger = logging.getLogger(__name__)


def now_ms() -> int:
    return time_ns() // 1_000_000


async def enqueue(db: AsyncSession, project: int, players: Iterable[str], *, seed: bool) -> None:
    at = now_ms()
    steam_ids = sorted(set(players))
    if not steam_ids:
        return
    trusted = set(
        await db.scalars(
            select(Player.steam_id).where(
                Player.project_id == project,
                Player.steam_id.in_(steam_ids),
                Player.is_whitelisted,
            )
        )
    )
    values = [
        dict(project_id=project, steam_id=sid, requested_at=at, due_at=at)
        for sid in steam_ids
        if sid not in trusted
    ]
    logger.debug(
        "PostgreSQL: очередь игроков | проект=%d кандидатов=%d пропущено по белому списку=%d",
        project,
        len(values),
        len(trusted),
    )
    if not values:
        return
    stmt = insert(CollectionJob).values(values)
    stmt = stmt.on_conflict_do_update(
        index_elements=["project_id", "steam_id"],
        set_={
            "due_at": func.least(CollectionJob.due_at, at),
            "requested_at": func.greatest(at, CollectionJob.collected_at + 1),
        },
        where=CollectionJob.due_at.is_(None) if seed else CollectionJob.requested_at < at,
    )
    await db.execute(stmt)


async def enqueue_report(db: AsyncSession, project: int, steam_id: str, report: dict) -> bool:
    present = await db.scalar(
        select(PlayerPresence.steam_id).where(
            PlayerPresence.project_id == project,
            PlayerPresence.steam_id == steam_id,
            PlayerPresence.status.in_(("online", "afk")),
            ~select(Player.steam_id)
            .where(Player.project_id == project, Player.steam_id == steam_id, Player.is_whitelisted)
            .exists(),
        )
    )
    if present is None:
        return False

    # The moderation worker also locks the job before writing reports.
    at = now_ms()
    await db.execute(
        insert(CollectionJob)
        .values(project_id=project, steam_id=steam_id, requested_at=at)
        .on_conflict_do_nothing()
    )
    job = await db.get(CollectionJob, (project, steam_id), with_for_update=True)
    inserted = await db.scalar(
        insert(PlayerReport)
        .values(
            project_id=project,
            report_id=report["id"],
            steam_id=steam_id,
            created_at=report["created_at"],
            payload=report,
        )
        .on_conflict_do_nothing()
        .returning(PlayerReport.report_id)
    )
    if inserted is None:
        return False

    if not job.report_pending:
        job.due_at = at if job.due_at is None else min(at, job.due_at)
        job.report_pending = True
    return True


async def set_manual_whitelist(
    db: AsyncSession, project: int, steam_id: str, enabled: bool
) -> tuple[bool, str | None]:
    key = (project, steam_id)
    if enabled:
        statement = insert(Player).values(
            project_id=project, steam_id=steam_id, is_whitelisted=True, whitelist_reason="manual"
        )
        await db.execute(
            statement.on_conflict_do_update(
                index_elements=[Player.project_id, Player.steam_id],
                set_={"is_whitelisted": True, "whitelist_reason": "manual"},
                where=~Player.is_whitelisted,
            )
        )
    else:
        manual_entry = (
            Player.project_id == project,
            Player.steam_id == steam_id,
            Player.whitelist_reason == "manual",
        )
        if await db.scalar(select(Player.steam_id).where(*manual_entry)) is not None:
            presence = await db.get(PlayerPresence, key)
            job = None
            if presence is not None and presence.status in ("online", "afk"):
                # Match the collection worker's lock order before requeueing the player.
                await db.execute(
                    insert(CollectionJob)
                    .values(project_id=project, steam_id=steam_id, requested_at=now_ms())
                    .on_conflict_do_nothing()
                )
                job = await db.get(CollectionJob, key, with_for_update=True)
            removed = await db.scalar(
                update(Player)
                .where(*manual_entry)
                .values(is_whitelisted=False, whitelist_reason=None)
                .returning(Player.steam_id)
            )
            if removed is not None and job is not None:
                at = now_ms()
                job.requested_at = max(at, (job.collected_at or 0) + 1)
                job.due_at = at
    player = await db.get(Player, key)
    return (player.is_whitelisted, player.whitelist_reason) if player is not None else (False, None)


async def latest(db: AsyncSession, project: int, sid: str, source: str) -> Observation | None:
    return await db.scalar(
        select(Observation)
        .where(
            Observation.project_id == project,
            Observation.steam_id == sid,
            Observation.source == source,
        )
        .order_by(Observation.id.desc())
        .limit(1)
    )


async def archive(
    db: AsyncSession, project: int, sid: str, source: str, data: dict, *, params: dict | None = None
) -> int:
    observed_at = now_ms()
    await save_response(db, project, sid, source, observed_at, data, params=params)
    last = await latest(db, project, sid, source)
    if last is None or last.payload != data:
        db.add(
            Observation(
                project_id=project,
                steam_id=sid,
                source=source,
                observed_at=observed_at,
                payload=data,
                request_params=params,
            )
        )
    return observed_at


async def save_kill(
    db: AsyncSession, project: int, server: int, sid: str, kill: Kill, payload: dict
) -> None:
    stmt = insert(CombatKill).values(
        project_id=project,
        server_id=server,
        steam_id=sid,
        event_id=kill.id,
        at=kill.created_at,
        facts=kill.model_dump(),
        payload=payload,
    )
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=["project_id", "event_id"],
            set_={"facts": stmt.excluded.facts, "payload": stmt.excluded.payload},
            where=or_(
                CombatKill.payload.is_distinct_from(stmt.excluded.payload),
                CombatKill.facts.is_distinct_from(stmt.excluded.facts),
            ),
        )
    )


async def reference_bans(
    db: AsyncSession, project: int, signed_at: int | None, session: Session, rules: Patterns
) -> tuple[Ban, ...]:
    cutoff = session.connected_at - rules.P04.minutes * MINUTE
    query = ReferenceBan.at.between(cutoff, session.connected_at)
    if signed_at is not None:
        width = max(P01_TRIAL_SECONDS, rules.P01.tolerance_seconds) * 1000
        query = or_(query, ReferenceBan.signed_at.between(signed_at - width, signed_at + width))
    trusted = (
        select(Player.steam_id)
        .where(
            Player.project_id == ReferenceBan.project_id,
            Player.steam_id == ReferenceBan.steam_id,
            Player.is_whitelisted,
        )
        .exists()
    )
    # Eligibility was cached at sync time, but the verdict may have changed since then.
    rejected = (
        select(Decision.id)
        .where(
            Decision.project_id == ReferenceBan.project_id,
            Decision.steam_id == ReferenceBan.steam_id,
            Decision.external_id == ReferenceBan.ban_id,
            Decision.state == "confirmed",
            or_(
                Decision.verdict.in_(("false_positive", "inconclusive")),
                Decision.primary_pattern.in_(REGISTRATION | {MANUAL_REG}),
            ),
        )
        .exists()
    )
    records = await db.scalars(
        select(ReferenceBan)
        .where(
            ReferenceBan.project_id == project,
            ReferenceBan.eligible,
            ~trusted,
            ~rejected,
            ReferenceBan.steam_id != session.steam_id,
            query,
        )
        .order_by(ReferenceBan.ban_id)
    )
    return tuple(
        Ban(
            record.ban_id,
            record.steam_id,
            record.at,
            record.signed_at,
            record.server_id,
            record.pirated,
        )
        for record in records
    )


async def save_decision(db: AsyncSession, session: Session, matches: dict, rules: Patterns) -> None:
    if not matches:
        return
    decision = await db.scalar(
        select(Decision)
        .where(
            Decision.project_id == session.project_id,
            Decision.steam_id == session.steam_id,
            Decision.server_id == session.server_id,
            Decision.connected_at == session.connected_at,
        )
        .with_for_update()
    )
    if decision is None:
        decision = Decision(
            project_id=session.project_id,
            steam_id=session.steam_id,
            server_id=session.server_id,
            connected_at=session.connected_at,
            joined_at=session.joined_at,
            matches={},
            state="recorded",
        )
        db.add(decision)
    # Keep the first evidence and freeze the dispatch reason once an action has been claimed.
    if decision.state in {"sending", "confirmed", "superseded", "failed", "cancelled"}:
        return
    previous_primary = decision.primary_pattern
    previous = {
        code: match for code, match in decision.matches.items() if current_match(code, match, rules)
    }
    # P02 depends on the exact P01 window, even when P02's own settings did not change.
    if "P01" not in previous:
        previous.pop("P02", None)
    if decision.joined_at is None:
        decision.joined_at = session.joined_at
    decision.matches = {**matches, **previous}
    decision.primary_pattern, decision.action = outcome(decision.matches)
    if decision.state == "pending" and decision.action != "ban":
        decision.state = "recorded"
    enforce = decision.action == "ban" and await autoban_enabled(db, session.project_id)
    if not enforce and decision.action == "ban" and decision.primary_pattern != previous_primary:
        await db.flush()
        logger.info(
            "Наблюдение: правило предлагает блокировку | решение=%s SteamID=%s "
            "проект=%s паттерн=%s | %s",
            decision.id,
            session.steam_id,
            session.project_id,
            decision.primary_pattern,
            describe(decision.primary_pattern, decision.matches[decision.primary_pattern]),
        )
    if (
        decision.action == "ban"
        and enforce
        and decision.state == "recorded"
        and matches.keys() - previous.keys()
    ):
        decision.state = "pending"
        await db.flush()
        logger.info(
            "Модерация: решение поставлено в очередь | решение=%s SteamID=%s паттерн=%s",
            decision.id,
            session.steam_id,
            decision.primary_pattern,
        )


async def claim_ban(
    db: AsyncSession, project: int, decision_id: int, pattern: str, ban_ip: str
) -> bool:
    # Serialize claims so a second worker cannot dispatch while the same player's PUT is unresolved.
    await db.execute(select(func.pg_advisory_xact_lock(912_438, project)))
    other = aliased(Decision)
    in_flight = (
        select(other.id)
        .where(
            other.project_id == project,
            other.steam_id == Decision.steam_id,
            other.state == "sending",
        )
        .exists()
    )
    claimed = await db.scalar(
        update(Decision)
        .where(
            Decision.project_id == project,
            Decision.id == decision_id,
            Decision.state == "pending",
            Decision.action == "ban",
            Decision.primary_pattern == pattern,
            Decision.ban_ip == ban_ip,
            ~in_flight,
        )
        .values(state="sending")
        .returning(Decision.id)
    )
    return claimed is not None
