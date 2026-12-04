import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from time import monotonic

import asyncpg

from app.core.config import DatabaseSettings

logger = logging.getLogger(__name__)


class DashboardUpdates:
    def __init__(self) -> None:
        self.changed = asyncio.Event()
        self._snapshot_lock = asyncio.Lock()
        self._snapshot_generation: asyncio.Event | None = None
        self._snapshot_at = 0.0
        self._snapshot: dict | None = None

    async def public_snapshot(self, load: Callable[[], Awaitable[dict]]) -> dict:
        async with self._snapshot_lock:
            generation = self.changed
            if (
                self._snapshot is not None
                and self._snapshot_generation is generation
                and monotonic() - self._snapshot_at < 2
            ):
                return self._snapshot
            snapshot = await load()
            self._snapshot, self._snapshot_generation, self._snapshot_at = (
                snapshot,
                generation,
                monotonic(),
            )
            return snapshot

    def notify(self, *_notification: object) -> None:
        self.changed.set()
        self.changed = asyncio.Event()

    async def listen(self, settings: DatabaseSettings) -> None:
        while True:
            connection = None
            try:
                connection = await asyncpg.connect(
                    host=settings.db_host,
                    port=settings.db_port,
                    user=settings.db_user,
                    password=settings.db_password.get_secret_value(),
                    database=settings.db_name,
                    timeout=5,
                )
                disconnected = asyncio.Event()
                connection.add_termination_listener(
                    lambda _connection, signal=disconnected: signal.set()
                )
                await connection.add_listener("rustapp_dashboard", self.notify)
                self.notify()
                await disconnected.wait()
            except (OSError, TimeoutError, asyncpg.PostgresError) as exc:
                logger.warning("Мониторинг: прервана подписка PostgreSQL (%s)", type(exc).__name__)
            finally:
                if connection is not None and not connection.is_closed():
                    with suppress(TimeoutError, OSError, asyncpg.PostgresError):
                        await connection.close(timeout=2)
            await asyncio.sleep(2)
