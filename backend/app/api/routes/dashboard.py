import asyncio
import json
import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from string import Template
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.rustapp.moderation import is_player
from app.crud import telegram_access
from app.crud.moderation import now_ms, set_manual_whitelist
from app.crud.moderation_control import (
    autoban_enabled,
    player_poll_seconds,
    project_patterns,
    set_autoban,
    set_p01_tolerance,
    set_player_poll_seconds,
)
from app.crud.projects import project_player_growth, project_snapshots
from app.models import (
    CollectionJob,
    CombatDeath,
    CombatKill,
    Decision,
    ModerationControl,
    Player,
    PlayerPresence,
    ProjectPlayerCount,
    ProjectSnapshot,
    RustAppRequest,
    TelegramSubscription,
)
from app.models.moderation import RegistrationBatch, TelegramContact, TelegramGrant
from app.services.dashboard.batches import BatchChange, change_batch, list_batches
from app.services.dashboard.decisions import decision_details, decision_summary
from app.services.dashboard.roster import STEAM_AVATAR_HOSTS, online_players
from app.services.moderation.facts import MAX_P01_SECONDS, Patterns

logger = logging.getLogger(__name__)

ASSETS = Path(__file__).resolve().parents[2] / "static" / "dashboard"
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: "
        + " ".join(f"https://{host}" for host in STEAM_AVATAR_HOSTS)
    ),
    "X-Content-Type-Options": "nosniff",
}
REMOTE_EDIT_ROUTES = {
    "/api/dashboard/autoban",
    "/api/dashboard/telegram-access",
    "/api/dashboard/poll-interval",
    "/api/dashboard/p01-tolerance",
    "/api/dashboard/registration-batches",
    "/api/dashboard/players/{steam_id}/whitelist",
}


def public_dashboard(request: Request) -> bool:
    return getattr(request.app.state, "dashboard_public", False)


async def dashboard_access(request: Request) -> None:
    if public_dashboard(request):
        if request.method in {"GET", "HEAD"}:
            return
        route = getattr(request.scope.get("route"), "path", None)
        if request.method != "PUT" or route not in REMOTE_EDIT_ROUTES:
            raise HTTPException(status_code=405, detail="Действие доступно только локально")
        return
    if request.url.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise HTTPException(status_code=403, detail="Панель доступна локально")


router = APIRouter(dependencies=[Depends(dashboard_access)])


@router.get("/ready", include_in_schema=False)
async def dashboard_ready(request: Request) -> dict[str, str]:
    sessions = getattr(request.app.state, "dashboard_sessions", None)
    if sessions is None:
        raise HTTPException(status_code=503, detail="PostgreSQL не настроена", headers=HEADERS)
    try:
        async with sessions() as db:
            await db.execute(select(CombatDeath.event_id).limit(0))
            await db.execute(select(ModerationControl).limit(0))
            await db.execute(select(RegistrationBatch).limit(0))
            await db.execute(select(TelegramSubscription.username).limit(0))
            await db.execute(select(TelegramGrant.id).limit(0))
            await db.execute(select(TelegramContact.chat_id).limit(0))
            await db.execute(select(ProjectSnapshot.project_id).limit(0))
            await db.execute(select(ProjectPlayerCount.project_id).limit(0))
    except (OSError, SQLAlchemyError):
        raise HTTPException(
            status_code=503, detail="PostgreSQL или миграции пока недоступны", headers=HEADERS
        ) from None
    return {"status": "ready"}


PAGE_TITLES = {
    "overview": "Обзор проекта",
    "players": "Игроки",
    "decisions": "Решения модерации",
    "rules": "Правила модерации",
    "telegram": "Telegram · доступ и диалоги",
}


@router.get("/", include_in_schema=False)
@router.get("/players", include_in_schema=False)
@router.get("/decisions", include_in_schema=False)
@router.get("/rules", include_in_schema=False)
@router.get("/telegram", include_in_schema=False)
def page(request: Request) -> HTMLResponse:
    current = request.scope["route"].path.lstrip("/") or "overview"
    attributes = {}
    for name in PAGE_TITLES:
        attributes[f"{name}_current"] = 'aria-current="page"' if name == current else ""
        attributes[f"{name}_hidden"] = "" if name == current else "hidden"
    template = Template((ASSETS / "index.html").read_text(encoding="utf-8"))
    html = template.substitute(page=current, title=PAGE_TITLES[current], **attributes)
    return HTMLResponse(html, headers=HEADERS)


@router.get("/dashboard-assets/{name}", include_in_schema=False)
async def asset(name: str) -> FileResponse:
    if name in {"dashboard.js", "glass.css"} or (
        name.startswith("chunk-") and name.endswith(".js")
    ):
        built = ASSETS / "dist" / name
        if not built.is_file():
            if name.startswith("chunk-"):
                raise HTTPException(status_code=404)
            raise HTTPException(status_code=503, detail="Соберите панель: npm run build в frontend")
        return FileResponse(built, headers=HEADERS)
    if name not in {
        "dashboard.css",
        "charts.js",
        "rustapp-logo.js",
        "logo-shaders.js",
        "rustapp-mark.png",
        "rustapp-mark.sdf",
        "rustapp.ico",
        "manrope-latin.woff2",
        "manrope-cyrillic.woff2",
    }:
        raise HTTPException(status_code=404)
    return FileResponse(ASSETS / name, headers=HEADERS)


class ModeratorVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    verdict: Literal["confirmed_cheating", "false_positive", "inconclusive"]
    note: str = Field(default="", max_length=2000)


class GrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["list", "issue", "revoke", "contacts"]
    query: str = Field(default="", max_length=100)
    page: int = Field(default=1, ge=1, le=2**31 - 1)
    discord_id: str = Field(default="", max_length=20)
    permissions: list[str] = Field(
        default_factory=list, max_length=len(telegram_access.PERMISSIONS)
    )
    id: int | None = Field(default=None, gt=0, le=2**63 - 1)


class EnabledSetting(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool


class PollIntervalSetting(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seconds: int = Field(strict=True, ge=10, le=180)


class P01ToleranceSetting(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seconds: int = Field(strict=True, ge=0, le=MAX_P01_SECONDS)


def verify_same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    public = public_dashboard(request)
    scheme = "https" if public else request.url.scheme
    expected = f"{scheme}://{request.url.netloc}"
    if (public or origin is not None) and origin != expected:
        raise HTTPException(status_code=403, detail="Запрос должен исходить со страницы панели")


def invalidate_public_snapshot(request: Request) -> None:
    if public_dashboard(request):
        request.app.state.dashboard_updates.notify()


@router.put("/api/dashboard/telegram-access", include_in_schema=False)
async def manage_access(request: Request, response: Response, body: GrantRequest) -> dict:
    verify_same_origin(request)
    response.headers.update(HEADERS)
    secret = getattr(request.app.state, "telegram_admin_token", None)
    if public_dashboard(request) or secret:
        if not secret or len(secret.get_secret_value()) < 32:
            raise HTTPException(403, "Настройте APP_TELEGRAM_ADMIN_TOKEN на хосте.")
        supplied = request.headers.get("X-RustApp-Admin", "")
        if not secrets.compare_digest(supplied.encode(), secret.get_secret_value().encode()):
            raise HTTPException(403, "Неверный секрет владельца.")
    sessions = request.app.state.dashboard_sessions
    project = request.app.state.dashboard_project
    if sessions is None:
        raise HTTPException(503, "PostgreSQL не настроена")
    result = {"permissions": telegram_access.PERMISSIONS}
    try:
        async with sessions.begin() as db:
            if body.action == "contacts":
                return await telegram_access.list_contacts(db, project, body.query, body.page)
            if body.action == "issue":
                result["key"] = await telegram_access.issue(
                    db, project, body.discord_id, body.permissions
                )
            elif body.action == "revoke":
                if body.id is None:
                    raise HTTPException(422, "Выберите ключ.")
                await telegram_access.revoke(db, project, body.id)
            result["grants"] = await telegram_access.list_grants(db, project)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except IntegrityError:
        raise HTTPException(409, "Ключ уже выдан. Обновите список.") from None
    except (OSError, SQLAlchemyError):
        raise HTTPException(503, "Не удалось получить данные о доступе.") from None
    if body.action != "list":
        invalidate_public_snapshot(request)
    return result


@router.put("/api/dashboard/autoban", include_in_schema=False)
async def update_autoban(request: Request, response: Response, body: EnabledSetting) -> dict:
    verify_same_origin(request)
    response.headers.update(HEADERS)
    sessions = request.app.state.dashboard_sessions
    if sessions is None:
        raise HTTPException(status_code=503, detail="PostgreSQL не настроена", headers=HEADERS)
    project = request.app.state.dashboard_project
    try:
        async with sessions.begin() as db:
            await set_autoban(db, project, body.enabled)
    except (OSError, SQLAlchemyError):
        raise HTTPException(
            status_code=503, detail="Не удалось сохранить настройку автобанов", headers=HEADERS
        ) from None
    logger.info(
        "Автобаны %s через панель | проект=%d", "включены" if body.enabled else "выключены", project
    )
    invalidate_public_snapshot(request)
    return body.model_dump()


@router.put("/api/dashboard/poll-interval", include_in_schema=False)
async def update_poll_interval(
    request: Request, response: Response, body: PollIntervalSetting
) -> dict:
    verify_same_origin(request)
    response.headers.update(HEADERS)
    sessions = request.app.state.dashboard_sessions
    if sessions is None:
        raise HTTPException(status_code=503, detail="PostgreSQL не настроена", headers=HEADERS)
    project = request.app.state.dashboard_project
    try:
        async with sessions.begin() as db:
            await set_player_poll_seconds(db, project, body.seconds)
    except (OSError, SQLAlchemyError):
        raise HTTPException(
            status_code=503, detail="Не удалось сохранить интервал проверок", headers=HEADERS
        ) from None
    logger.info("Интервал проверок изменён | проект=%d интервал=%d с", project, body.seconds)
    invalidate_public_snapshot(request)
    return body.model_dump()


@router.put("/api/dashboard/p01-tolerance", include_in_schema=False)
async def update_p01_tolerance(
    request: Request, response: Response, body: P01ToleranceSetting
) -> dict:
    verify_same_origin(request)
    response.headers.update(HEADERS)
    sessions = request.app.state.dashboard_sessions
    if sessions is None:
        raise HTTPException(status_code=503, detail="PostgreSQL не настроена", headers=HEADERS)
    project = request.app.state.dashboard_project
    try:
        async with sessions.begin() as db:
            await set_p01_tolerance(db, project, body.seconds)
    except (OSError, SQLAlchemyError):
        raise HTTPException(
            status_code=503, detail="Не удалось сохранить допуск P01", headers=HEADERS
        ) from None
    logger.info("Допуск P01 изменён | проект=%d допуск=%d с", project, body.seconds)
    invalidate_public_snapshot(request)
    return body.model_dump()


@router.put("/api/dashboard/registration-batches", include_in_schema=False)
async def update_batches(request: Request, response: Response, body: BatchChange) -> dict:
    verify_same_origin(request)
    response.headers.update(HEADERS)
    sessions = request.app.state.dashboard_sessions
    if sessions is None:
        raise HTTPException(status_code=503, detail="PostgreSQL не настроена", headers=HEADERS)
    project = request.app.state.dashboard_project
    try:
        async with sessions.begin() as db:
            await change_batch(db, project, body)
            result = await list_batches(db, project)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc), headers=HEADERS) from None
    except (OSError, SQLAlchemyError):
        raise HTTPException(
            status_code=503, detail="Не удалось изменить P19", headers=HEADERS
        ) from None
    invalidate_public_snapshot(request)
    return {"registration_batches": result}


@router.put("/api/dashboard/players/{steam_id}/whitelist", include_in_schema=False)
async def update_whitelist(
    request: Request, response: Response, steam_id: str, body: EnabledSetting
) -> dict:
    verify_same_origin(request)
    response.headers.update(HEADERS)
    if not is_player(steam_id):
        raise HTTPException(status_code=422, detail="Некорректный SteamID")
    sessions = request.app.state.dashboard_sessions
    if sessions is None:
        raise HTTPException(status_code=503, detail="PostgreSQL не настроена", headers=HEADERS)
    try:
        async with sessions.begin() as db:
            trusted, reason = await set_manual_whitelist(
                db, request.app.state.dashboard_project, steam_id, body.enabled
            )
    except (OSError, SQLAlchemyError):
        raise HTTPException(
            status_code=503, detail="Не удалось изменить белый список", headers=HEADERS
        ) from None
    invalidate_public_snapshot(request)
    return {"trusted": trusted, "whitelist_reason": reason}


@router.get("/api/dashboard/decisions/{decision_id}", include_in_schema=False)
async def read_decision(request: Request, response: Response, decision_id: int) -> dict:
    response.headers.update(HEADERS)
    return await access_decision(request, decision_id)


@router.put("/api/dashboard/decisions/{decision_id}", include_in_schema=False)
async def review_decision(
    request: Request, response: Response, decision_id: int, body: ModeratorVerdict
) -> dict:
    verify_same_origin(request)
    response.headers.update(HEADERS)
    return await access_decision(request, decision_id, body)


async def access_decision(
    request: Request, decision_id: int, body: ModeratorVerdict | None = None
) -> dict:
    sessions = request.app.state.dashboard_sessions
    if sessions is None:
        raise HTTPException(status_code=503, detail="PostgreSQL не настроена", headers=HEADERS)
    try:
        async with sessions.begin() as db:
            query = select(Decision).where(
                Decision.id == decision_id,
                Decision.project_id == request.app.state.dashboard_project,
            )
            decision = await db.scalar(query if body is None else query.with_for_update())
            if decision is None:
                raise HTTPException(status_code=404, detail="Решение не найдено", headers=HEADERS)
            if body is not None and (body.verdict, body.note) != (
                decision.verdict,
                decision.verdict_note,
            ):
                decision.verdict = body.verdict
                decision.verdict_note = body.note
                decision.verdict_at = now_ms()
            return decision_details(decision, public=public_dashboard(request))
    except (OSError, SQLAlchemyError):
        raise HTTPException(
            status_code=503, detail="PostgreSQL или миграции пока недоступны", headers=HEADERS
        ) from None


@router.get("/api/dashboard", include_in_schema=False)
async def dashboard(request: Request, response: Response) -> dict:
    response.headers.update(HEADERS)
    return await read_snapshot(request)


@router.get("/api/dashboard/events", include_in_schema=False)
async def dashboard_events(request: Request) -> StreamingResponse:
    if request.app.state.dashboard_sessions is None:
        raise HTTPException(status_code=503, detail="PostgreSQL не настроена", headers=HEADERS)
    return StreamingResponse(
        stream_snapshots(request),
        media_type="text/event-stream",
        headers={**HEADERS, "X-Accel-Buffering": "no"},
    )


async def stream_snapshots(request: Request) -> AsyncIterator[str]:
    updates = request.app.state.dashboard_updates
    while True:
        changed = updates.changed
        try:
            data = await read_snapshot(request)
        except HTTPException as exc:
            yield f"event: unavailable\ndata: {json.dumps(str(exc.detail), ensure_ascii=False)}\n\n"
        else:
            serialized = json.dumps(
                jsonable_encoder(data), ensure_ascii=False, separators=(",", ":")
            )
            yield f"event: snapshot\ndata: {serialized}\n\n"
        with suppress(TimeoutError):
            await asyncio.wait_for(changed.wait(), timeout=15)
            await asyncio.sleep(0.3)


async def read_snapshot(request: Request) -> dict:
    if public_dashboard(request):
        return await request.app.state.dashboard_updates.public_snapshot(
            lambda: query_snapshot(request)
        )
    return await query_snapshot(request)


async def query_snapshot(request: Request) -> dict:
    sessions = request.app.state.dashboard_sessions
    if sessions is None:
        raise HTTPException(status_code=503, detail="PostgreSQL не настроена", headers=HEADERS)
    project = request.app.state.dashboard_project
    now = datetime.now(UTC)
    public = public_dashboard(request)
    current_minute = now.replace(second=0, microsecond=0)
    first_minute = current_minute - timedelta(minutes=59)
    now_ms = int(now.timestamp() * 1000)

    jobs = (
        select(
            CollectionJob.steam_id,
            CollectionJob.due_at,
            PlayerPresence.status,
            Player.is_whitelisted,
        )
        .outerjoin(
            PlayerPresence,
            (PlayerPresence.project_id == CollectionJob.project_id)
            & (PlayerPresence.steam_id == CollectionJob.steam_id),
        )
        .outerjoin(
            Player,
            (Player.project_id == CollectionJob.project_id)
            & (Player.steam_id == CollectionJob.steam_id),
        )
        .where(CollectionJob.project_id == project)
        .subquery()
    )
    scheduled = jobs.c.due_at.is_not(None) & jobs.c.is_whitelisted.is_not(True)
    waiting = scheduled & (jobs.c.status == "online")
    bucket = func.date_trunc("minute", RustAppRequest.requested_at)
    try:
        async with sessions() as db:
            counts = (
                await db.execute(
                    select(
                        func.count().filter(waiting),
                        func.count().filter(waiting & (jobs.c.due_at <= now_ms)),
                        func.count().filter(scheduled & (jobs.c.status == "afk")),
                    ).select_from(jobs)
                )
            ).one()
            player_counts = (
                await db.execute(
                    select(func.count(), func.count().filter(Player.is_whitelisted))
                    .select_from(Player)
                    .where(Player.project_id == project)
                )
            ).one()
            kill_count = await db.scalar(
                select(func.count()).select_from(CombatKill).where(CombatKill.project_id == project)
            )
            timeline = dict(
                (
                    await db.execute(
                        select(bucket, func.count())
                        .where(
                            RustAppRequest.requested_at >= first_minute,
                        )
                        .group_by(bucket)
                    )
                ).all()
            )
            request_count = await db.scalar(
                select(func.count())
                .select_from(RustAppRequest)
                .where(
                    RustAppRequest.requested_at >= now - timedelta(hours=1),
                )
            )
            roster = await online_players(db, project, now_ms)
            needs_review = (
                (Decision.action == "ban")
                & Decision.state.in_(("confirmed", "failed"))
                & Decision.external_id.is_not(None)
                & Decision.verdict.is_(None)
            )
            unreviewed_bans = await db.scalar(
                select(func.count())
                .select_from(Decision)
                .where(Decision.project_id == project, needs_review)
            )
            decisions = (
                await db.scalars(
                    select(Decision)
                    .where(
                        Decision.project_id == project,
                    )
                    .order_by(needs_review.desc(), Decision.id.desc())
                    .limit(40)
                )
            ).all()
            project_details = await project_snapshots(db, project)
            player_growth = await project_player_growth(db, project, now)
            enabled = await autoban_enabled(db, project)
            poll_seconds = await player_poll_seconds(db, project)
            defaults = getattr(request.app.state, "dashboard_patterns", None) or Patterns()
            rules = await project_patterns(db, project, defaults)
            batches = await list_batches(db, project)
            telegram_subscribers = await dashboard_subscribers(db, project, public=public)
    except (OSError, SQLAlchemyError):
        raise HTTPException(
            status_code=503, detail="PostgreSQL или миграции пока недоступны", headers=HEADERS
        ) from None

    return {
        "can_review_decisions": not public,
        "project": project,
        "moderation_server_id": getattr(request.app.state, "dashboard_server", None),
        "project_details": project_details,
        "player_growth": player_growth,
        "updated_at": now.isoformat(),
        "queue": counts[0],
        "ready": counts[1],
        "afk": counts[2],
        "trusted": player_counts[1],
        "storage": {"players": player_counts[0], "kills": kill_count},
        "requests_hour": request_count,
        "request_buckets": [
            timeline.get(first_minute + timedelta(minutes=index), 0) for index in range(60)
        ],
        "autoban_enabled": enabled,
        "poll_seconds": poll_seconds,
        "p01_tolerance_seconds": rules.P01.tolerance_seconds,
        "registration_batches": batches,
        "players": roster,
        "decisions": [decision_summary(decision) for decision in decisions],
        "telegram_subscribers": telegram_subscribers,
        "unreviewed_bans": unreviewed_bans,
    }


async def dashboard_subscribers(db: AsyncSession, project: int, *, public: bool) -> list[dict]:
    columns = (
        TelegramSubscription.dashboard_id,
        TelegramSubscription.display_name,
        TelegramSubscription.username,
    )
    if not public:
        columns += (TelegramSubscription.subscribed_at,)
    rows = await db.execute(
        select(*columns)
        .where(telegram_access.authorized(project, TelegramSubscription.chat_id))
        .order_by(TelegramSubscription.dashboard_id)
    )
    return [
        {
            "number": str(number), "name": name, "username": username,
            **({"since": extra[0].isoformat()} if extra else {}),
        }
        for number, name, username, *extra in rows
    ]
