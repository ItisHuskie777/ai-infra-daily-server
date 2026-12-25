from collections.abc import Callable
from dataclasses import dataclass

from app.adapters import ids
from app.adapters.database import ImplementsDatabase
from app.adapters.ids import ImplementsIds
from app.repositories.audit_log import AuditLogRepository
from app.repositories.leases import ImplementsLeaseRepository
from app.repositories.leases import LeaseRepository
from app.repositories.maintenance_runs import MaintenanceRunRepository
from app.repositories.outbox_sending import OutboxSendingRepository
from app.repositories.pool_keywords import PoolKeywordRepository
from app.repositories.reader_interests import ReaderInterestRepository
from app.repositories.retention import RetentionRepository


@dataclass(frozen=True, slots=True)
class MaintenanceContext:
    """What the daily maintenance may use: the database alone. Its clock is that of the
    database too."""

    database: ImplementsDatabase
    # A second connection for the heartbeat of the lease, which has its own thread.
    connect: Callable[[], ImplementsDatabase]
    ids: ImplementsIds
    audit_log: AuditLogRepository
    interests: ReaderInterestRepository
    keywords: PoolKeywordRepository
    leases: ImplementsLeaseRepository
    outbox: OutboxSendingRepository
    retention: RetentionRepository
    runs: MaintenanceRunRepository

    async def close(self) -> None:
        await self.database.close()


def default(connect: Callable[[], ImplementsDatabase]) -> MaintenanceContext:
    database = connect()

    return MaintenanceContext(
        database=database,
        connect=connect,
        ids=ids.default(),
        audit_log=AuditLogRepository(database),
        interests=ReaderInterestRepository(database),
        keywords=PoolKeywordRepository(database),
        leases=LeaseRepository(database),
        outbox=OutboxSendingRepository(database),
        retention=RetentionRepository(database),
        runs=MaintenanceRunRepository(database),
    )
