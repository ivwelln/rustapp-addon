import logging
import re
from math import ceil

import httpx2
from sqlalchemy import func, literal, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.rustapp.retry_after import parse_retry_after
from app.crud.telegram_access import authorized
from app.models.moderation import TelegramRustAppAlert, TelegramSubscription

logger = logging.getLogger(__name__)


def safe_endpoint(request: httpx2.Request) -> str:
    # Never forward URLs, identifiers or raw errors.
    path = request.url.path
    player = re.fullmatch(r"/players/[^/]+/([a-z-]+)", path)
    if player:
        path = f"/players/{{steam_id}}/{player[1]}"
    elif path not in {
        "/auth/handshake",
        "/ban/browse",
        "/players/browse-full",
        "/project",
        "/court",
        "/tariff/",
    }:
        path = "/…"
    return f"{request.method} {request.url.host}{path}"


async def queue_alert(
    sessions: async_sessionmaker[AsyncSession],
    request: httpx2.Request,
    problem: str,
    retry_after: str | None = None,
) -> None:
    project = int(request.headers["project-id"])
    alert = TelegramRustAppAlert
    seconds = parse_retry_after(retry_after)
    retry = ceil(seconds) if seconds is not None and seconds < 2**63 else None
    statement = insert(alert).from_select(
        [
            "chat_id",
            "project_id",
            "endpoint",
            "problem",
            "occurrences",
            "last_at",
            "due_at",
            "retry_seconds",
        ],
        select(
            TelegramSubscription.chat_id,
            literal(project),
            literal(safe_endpoint(request)),
            literal(problem),
            literal(1),
            func.now(),
            func.now(),
            literal(retry, type_=alert.retry_seconds.type),
        ).where(authorized(project, TelegramSubscription.chat_id, "errors")),
    )
    # Use an independent transaction: the failed request may roll back its own job.
    try:
        async with sessions.begin() as db:
            await db.execute(
                statement.on_conflict_do_update(
                    index_elements=[alert.chat_id, alert.project_id, alert.endpoint, alert.problem],
                    set_={
                        "occurrences": alert.occurrences + 1,
                        "last_at": func.now(),
                        "retry_seconds": retry,
                    },
                )
            )
    except (SQLAlchemyError, OSError) as exc:
        logger.warning(
            "Не удалось поставить уведомление RustApp в очередь | %s", type(exc).__name__
        )
