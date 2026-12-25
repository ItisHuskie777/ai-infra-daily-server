from abc import ABC
from abc import abstractmethod
from datetime import datetime
from datetime import timedelta
from typing import override

from app.adapters.database import ImplementsDatabase
from app.models import Model
from app.repositories._common import from_iso
from app.result import OnSuccess
from app.result import ServiceError


class LeaseError(ServiceError):
    HELD = "held"
    LOST = "lost"

    @override
    def service(self) -> str:
        return "leases"


class FencedLease(Model):
    name: str
    holder: str
    # One more at every acquisition, so a lease taken over is told from the old one.
    epoch: int
    expires_at: datetime


class ImplementsLeaseRepository(ABC):
    """Every time is the database's, so holders on machines whose clocks differ agree
    on when a lease ends."""

    @abstractmethod
    async def acquire(
        self, name: str, *, holder: str, duration: timedelta
    ) -> OnSuccess[FencedLease]:
        """`HELD` while a lease of that name is live, whoever holds it: `holder` is new
        for every run."""

    @abstractmethod
    async def renew(
        self, lease: FencedLease, *, duration: timedelta
    ) -> OnSuccess[FencedLease]:
        """Works after the lease expired too, as long as nobody took it over; then it
        is `LOST`."""

    @abstractmethod
    async def release(self, lease: FencedLease) -> OnSuccess[None]: ...

    @abstractmethod
    async def fence(self, lease: FencedLease) -> OnSuccess[None]:
        """MUST be the first statement of an `atomic` block, and the block MUST write
        nothing when the lease is `LOST`. It locks the lease until the block ends, so
        no takeover can come between this check and the writes that follow it."""


# Only a content run holds it.
CONTENT = "content"


async def stop_content_writes(db: ImplementsDatabase) -> None:
    """MUST be the first statement of an `atomic` block. Until its end no content run
    writes under its fence, so what the block changes comes before the publication of an
    edition or after it. The lease stays with its holder. The row is made when there was
    no run yet, as the first run would make it."""

    await db.execute(
        "INSERT INTO leases (name, holder, epoch, expires_at) "
        "VALUES (?, NULL, 0, app_now()) "
        "ON CONFLICT (name) DO UPDATE SET epoch = leases.epoch",
        (CONTENT,),
    )


class LeaseRepository(ImplementsLeaseRepository):
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    @override
    async def acquire(
        self, name: str, *, holder: str, duration: timedelta
    ) -> OnSuccess[FencedLease]:
        rows = await self._db.execute_returning(
            "INSERT INTO leases (name, holder, epoch, expires_at) "
            "VALUES (?, ?, 1, app_now_plus(?)) "
            "ON CONFLICT (name) DO UPDATE SET holder = excluded.holder, "
            "epoch = leases.epoch + 1, expires_at = excluded.expires_at "
            "WHERE leases.holder IS NULL OR leases.expires_at <= app_now() "
            "RETURNING epoch, expires_at",
            (name, holder, duration.total_seconds()),
        )

        if len(rows) == 0:
            return LeaseError.HELD

        return FencedLease(
            name=name,
            holder=holder,
            epoch=int(str(rows[0]["epoch"])),
            expires_at=from_iso(rows[0]["expires_at"]),
        )

    @override
    async def renew(
        self, lease: FencedLease, *, duration: timedelta
    ) -> OnSuccess[FencedLease]:
        rows = await self._db.execute_returning(
            "UPDATE leases SET expires_at = app_now_plus(?) "
            "WHERE name = ? AND holder = ? AND epoch = ? RETURNING expires_at",
            (duration.total_seconds(), lease.name, lease.holder, lease.epoch),
        )

        if len(rows) == 0:
            return LeaseError.LOST

        return lease.model_copy(update={"expires_at": from_iso(rows[0]["expires_at"])})

    @override
    async def release(self, lease: FencedLease) -> OnSuccess[None]:
        changed = await self._db.execute(
            "UPDATE leases SET holder = NULL, expires_at = app_now() "
            "WHERE name = ? AND holder = ? AND epoch = ?",
            (lease.name, lease.holder, lease.epoch),
        )

        return LeaseError.LOST if changed == 0 else None

    @override
    async def fence(self, lease: FencedLease) -> OnSuccess[None]:
        # An update that changes no value takes the row lock on both engines.
        matched = await self._db.execute(
            "UPDATE leases SET holder = holder "
            "WHERE name = ? AND holder = ? AND epoch = ?",
            (lease.name, lease.holder, lease.epoch),
        )

        return LeaseError.LOST if matched == 0 else None
