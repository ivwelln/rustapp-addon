"""Project-scoped Telegram permissions; an existing subscription alone grants nothing."""

import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta
from math import ceil

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.moderation import (
    BatchNotice,
    Decision,
    RegistrationBatch,
    TelegramBanNotification,
    TelegramKDNotice,
    TelegramRustAppAlert,
    TelegramSubscription,
)
from app.models.moderation import TelegramActivationLimit as Limit
from app.models.moderation import TelegramGrant as Grant
from app.services.moderation.subscriptions import unsubscribe

PERMISSIONS = {
    "stats": "Статистика запросов и новых игроков",
    "decisions": "Просмотр решений и банов",
    "notifications": "Уведомления о блокировках",
    "errors": "Сбои и ограничения RustApp",
    "cards": "Карточки K/D и авторега",
    "screenshots": "Скриншоты ALKAD к карточкам игроков",
    "whitelist": "Добавление в белый список",
    "ban": "Ручная бессрочная блокировка за чит",
    "batches": "Проверка серий P20 и добавление в P19",
    "autoban": "Включение и выключение автобанов",
    "interval": "Изменение интервала проверки",
}


def grant_filter(project, actor, permission: str | None = None):
    criteria = [
        Grant.project_id == project,
        Grant.chat_id == actor,
        Grant.chat_id > 0,
        Grant.revoked_at.is_(None),
    ]
    if permission:
        criteria.append(Grant.permissions.contains([permission]))
    return criteria


def authorized(project, actor, permission: str | None = None):
    return select(Grant.id).where(*grant_filter(project, actor, permission)).exists()


async def access(db: AsyncSession, project: int, actor: int) -> Grant | None:
    # Hold a read lock until a requested operation finishes. Revocation takes a write lock.
    return await db.scalar(
        select(Grant).where(*grant_filter(project, actor)).with_for_update(read=True)
    )


def digest(key: str) -> str:
    return hashlib.sha256(key.encode("ascii")).hexdigest()


async def issue(db: AsyncSession, project: int, discord: str, permissions: list[str]) -> str:
    if not re.fullmatch(r"[1-9][0-9]{16,19}", discord) or int(discord) >= 2**64:
        raise ValueError("Укажите числовой Discord ID, не имя пользователя.")
    rights = set(permissions)
    if not rights or not rights <= PERMISSIONS.keys():
        raise ValueError("Выберите права из списка.")
    if rights & {"ban", "whitelist", "screenshots"} and "cards" not in rights:
        raise ValueError("Для действий и скриншотов нужны карточки игроков.")
    if "ban" in rights and "notifications" not in rights:
        raise ValueError("Для ручных банов нужны уведомления о блокировках.")
    old = await db.scalar(
        select(Grant)
        .where(Grant.project_id == project, Grant.discord_id == discord, Grant.revoked_at.is_(None))
        .with_for_update()
    )
    if old:
        if old.chat_id is not None or old.expires_at > datetime.now(UTC):
            raise ValueError("Для этого Discord ID уже есть ключ. Сначала отзовите его.")
        old.revoked_at = func.clock_timestamp()
        old.digest = None
        await db.flush()
    raw = f"rp{project}_{secrets.token_urlsafe(24)}"
    db.add(
        Grant(
            project_id=project, discord_id=discord, digest=digest(raw), permissions=sorted(rights)
        )
    )
    await db.flush()
    return raw


async def clear_project(db: AsyncSession, project: int, actor: int) -> None:
    # Subscriptions are global, but pending actions belong to a specific project.
    other = await db.scalar(
        select(Grant.id)
        .where(Grant.project_id != project, Grant.chat_id == actor, Grant.revoked_at.is_(None))
        .limit(1)
    )
    if not other:
        await unsubscribe(db, actor)
        return
    for model in (TelegramKDNotice, TelegramRustAppAlert):
        await db.execute(delete(model).where(model.project_id == project, model.chat_id == actor))
    await db.execute(
        delete(BatchNotice).where(
            BatchNotice.chat_id == actor,
            BatchNotice.batch_id.in_(
                select(RegistrationBatch.id).where(RegistrationBatch.project_id == project)
            ),
        )
    )
    await db.execute(
        delete(TelegramBanNotification).where(
            TelegramBanNotification.chat_id == actor,
            TelegramBanNotification.message_id.is_(None),
            TelegramBanNotification.decision_id.in_(
                select(Decision.id).where(Decision.project_id == project)
            ),
        )
    )


async def activate(db: AsyncSession, project: int, actor: int, key: str) -> Grant | None:
    if actor <= 0 or not re.fullmatch(rf"rp{project}_[A-Za-z0-9_-]{{32}}", key):
        return None
    # Serialize two different invitations redeemed by the same Telegram account.
    await db.execute(select(func.pg_advisory_xact_lock(912_440, project)))
    if await access(db, project, actor):
        return None
    grant = await db.scalar(
        select(Grant)
        .where(
            Grant.project_id == project,
            Grant.digest == digest(key),
            Grant.chat_id.is_(None),
            Grant.revoked_at.is_(None),
            Grant.expires_at > func.clock_timestamp(),
        )
        .with_for_update()
    )
    if not grant:
        return None
    # Never inherit a legacy subscription's buttons or pending sends.
    await clear_project(db, project, actor)
    grant.chat_id = actor
    grant.activated_at = func.clock_timestamp()
    grant.digest = None
    await db.flush()
    return grant


async def revoke(db: AsyncSession, project: int, key_id: int) -> None:
    grant = await db.scalar(
        select(Grant)
        .where(Grant.project_id == project, Grant.id == key_id, Grant.revoked_at.is_(None))
        .with_for_update()
    )
    if not grant:
        raise ValueError("Ключ недоступен или уже отозван.")
    grant.revoked_at = func.clock_timestamp()
    grant.digest = None
    if grant.chat_id:
        await clear_project(db, project, grant.chat_id)
    await db.flush()


async def list_grants(db: AsyncSession, project: int) -> list[dict]:
    rows = await db.execute(
        select(Grant, TelegramSubscription.display_name, TelegramSubscription.username)
        .outerjoin(TelegramSubscription, TelegramSubscription.chat_id == Grant.chat_id)
        .where(Grant.project_id == project)
        .order_by(Grant.id.desc())
    )
    now = datetime.now(UTC)
    return [
        dict(
            id=g.id,
            discord_id=g.discord_id,
            permissions=g.permissions,
            created_at=g.created_at,
            expires_at=g.expires_at,
            activated_at=g.activated_at,
            revoked_at=g.revoked_at,
            telegram_id=str(g.chat_id) if g.chat_id else None,
            name=name,
            username=username,
            status="revoked"
            if g.revoked_at
            else "active"
            if g.chat_id
            else "expired"
            if g.expires_at <= now
            else "pending",
        )
        for g, name, username in rows
    ]


FAILURE_LIMIT = 5
FAILURE_WINDOW = timedelta(minutes=10)
COOLDOWN = timedelta(minutes=15)


async def try_activation(
    db: AsyncSession, project: int, actor: int, key: str
) -> tuple[Grant | None, int]:
    """Return the grant or the number of seconds left in this account's cooldown."""
    now = datetime.now(UTC)
    # Lock only this actor's budget. Do not retain attempted keys, even as hashes.
    row = await db.scalar(
        insert(Limit)
        .values(project_id=project, chat_id=actor, failures=0, expires_at=now + FAILURE_WINDOW)
        .on_conflict_do_update(
            index_elements=[Limit.project_id, Limit.chat_id], set_={"failures": Limit.failures}
        )
        .returning(Limit)
        .execution_options(populate_existing=True)
    )
    if row.expires_at <= now:
        row.failures = 0
        row.expires_at = now + FAILURE_WINDOW
    elif row.failures >= FAILURE_LIMIT:
        return None, ceil((row.expires_at - now).total_seconds())
    if grant := await activate(db, project, actor, key):
        await db.delete(row)
        return grant, 0
    row.failures += 1
    if row.failures == FAILURE_LIMIT:
        row.expires_at = now + COOLDOWN
        return None, int(COOLDOWN.total_seconds())
    return None, 0
