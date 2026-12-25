import asyncio
import threading
from collections.abc import Callable
from datetime import timedelta
from types import TracebackType
from typing import Self

from app import logging
from app.adapters.database import ImplementsDatabase
from app.repositories.leases import FencedLease
from app.repositories.leases import LeaseRepository
from app.result import is_error

logger = logging.get_logger(__name__)


class LeaseHeartbeat:
    """Renews a lease for as long as the block runs, on a thread, an event loop and a
    database connection of its own, so a stage that keeps the main loop busy cannot
    let the lease expire. A lost lease does not stop the block: its owner reads
    `is_lost` between stages, and `fence` refuses what it still tries to publish."""

    def __init__(
        self,
        lease: FencedLease,
        *,
        connect: Callable[[], ImplementsDatabase],
        interval: timedelta = timedelta(seconds=20),
        duration: timedelta = timedelta(seconds=90),
    ) -> None:
        """`connect` is called on the new thread and must build a new database object:
        one that is in use belongs to another event loop."""

        self._lease = lease
        self._connect = connect
        self._interval = interval
        self._duration = duration
        self._stopped = threading.Event()
        self._lost = threading.Event()

        # A daemon, so a server that does not answer cannot keep the process alive.
        self._thread = threading.Thread(
            target=self._beat, name=f"lease-{lease.name}", daemon=True
        )

    @property
    def is_lost(self) -> bool:
        return self._lost.is_set()

    async def __aenter__(self) -> Self:
        self._thread.start()

        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._stopped.set()
        await asyncio.to_thread(self._thread.join)

    def _beat(self) -> None:
        with asyncio.Runner() as runner:
            database = self._connect()

            while not self._stopped.wait(self._interval.total_seconds()):
                runner.run(self._renew(database))

                if self.is_lost:
                    break

            runner.run(database.close())

    async def _renew(self, database: ImplementsDatabase) -> None:
        try:
            renewed = await LeaseRepository(database).renew(
                self._lease, duration=self._duration
            )
        except Exception:
            # The next beat tries again: the lease is still ours until it is taken.
            logger.exception(
                "The lease could not be renewed.", extra={"lease": self._lease.name}
            )

            return

        if is_error(renewed):
            self._lost.set()

            logger.error(
                "Another holder took the lease.", extra={"lease": self._lease.name}
            )
