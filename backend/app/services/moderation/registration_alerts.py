"""Telegram review of P20 suggestions. No callback can issue a ban."""

import httpx2
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.telegram import TelegramError, send_message
from app.crud.telegram_access import authorized
from app.models.moderation import BatchNotice, RegistrationBatch
from app.services.moderation.registration_scan import lock_batches
from app.services.moderation.subscriptions import unsubscribe
from app.services.moderation.telegram_format import registration_period, table


async def send_next_batch(
    sessions: async_sessionmaker[AsyncSession], http: httpx2.AsyncClient, token: SecretStr
) -> bool:
    async with sessions.begin() as db:
        result = await db.execute(
            select(BatchNotice, RegistrationBatch)
            .join(RegistrationBatch)
            .where(
                BatchNotice.message_id.is_(None),
                RegistrationBatch.mode == "suggested",
                authorized(RegistrationBatch.project_id, BatchNotice.chat_id, "batches"),
            )
            .order_by(BatchNotice.batch_id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if not (pair := result.first()):
            return False
        notice, batch = pair
        st = batch.stats
        summary = table(
            [
                ("Аккаунты", str(st["total"])),
                ("Баны за читы", str(st["seeds"])),
                ("Разные IP", str(st["ips"])),
                ("Провайдеры", str(st["providers"])),
            ]
        )
        message = (
            "<b>🔎 P20 · Возможная серия авторегов</b>\n"
            f"{registration_period(batch.start_s, batch.end_s)}\n"
            f"<b>Без активного бана: {st['clear']}</b> · окно {batch.end_s - batch.start_s} с\n"
            f"{summary}\n"
            "<i>P19 включает только оповещения, без автобанов.</i>"
        )
        keyboard = [
            [{"text": label, "callback_data": f"batch:{mode}:{batch.id}"}]
            for mode, label in (
                ("review", "Добавить в P19 · приоритет"),
                ("observe", "Включить наблюдение"),
                ("ignored", "Игнорировать"),
            )
        ]
        try:
            notice.message_id = await send_message(
                http, token, notice.chat_id, message, keyboard=keyboard, html=True
            )
        except TelegramError as exc:
            if not exc.chat_unavailable:
                raise
            await unsubscribe(db, notice.chat_id)
        return True


async def handle_batch(
    db: AsyncSession, project: int, actor: int, message: int, key: int, mode: str
) -> str:
    await lock_batches(db, project)
    batch = await db.scalar(
        select(RegistrationBatch)
        .join(BatchNotice)
        .where(
            RegistrationBatch.id == key,
            RegistrationBatch.project_id == project,
            RegistrationBatch.mode == "suggested",
            BatchNotice.chat_id == actor,
            BatchNotice.message_id == message,
        )
        .with_for_update()
    )
    if batch is None or mode not in ("review", "observe", "ignored"):
        return "Серия уже обработана или карточка устарела."
    batch.mode = mode
    batch.revision += 1
    if mode == "ignored":
        return "Серия исключена из предложений."
    return "Добавлено в P19. Автоматических блокировок по регистрации нет."
