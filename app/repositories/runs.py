from abc import ABC
from abc import abstractmethod
from datetime import datetime
from datetime import timedelta
from typing import override

from app.adapters.database import ImplementsDatabase
from app.adapters.database import Row
from app.models import Model
from app.models import RunStatus
from app.repositories._common import StoreError
from app.repositories._common import from_iso
from app.repositories._common import to_iso
from app.result import OnSuccess

_PIPELINE_LEASE = "pipeline"
_FAILED_OUTCOMES = (RunStatus.FAILED, RunStatus.CRASHED, RunStatus.ABANDONED)


class RunRecord(Model):
    id: str
    started_at: datetime
    # None while the run is in progress.
    finished_at: datetime | None
    stage: str
    outcome: RunStatus | None
    detail: str | None
    digest_id: str | None


class Lease(Model):
    holder: str
    expires_at: datetime


class ImplementsRunRepository(ABC):
    """Instrumentation: one row per pipeline run with the last stage reached (QA1),
    plus the lease that keeps two runs from overlapping."""

    @abstractmethod
    async def acquire_lease(
        self, holder: str, *, now: datetime, duration: timedelta
    ) -> bool:
        """Takes the pipeline lease unless another holder's lease is still live; the
        upsert only overwrites an expired lease, so two processes cannot both win."""

    @abstractmethod
    async def release_lease(self, holder: str) -> None: ...

    @abstractmethod
    async def lease(self) -> Lease | None:
        """The pipeline lease as stored, live or not; None when nobody holds it."""

    @abstractmethod
    async def abandon_unfinished(self, *, except_id: str, now: datetime) -> None:
        """Runs left open by a killed process; only called while holding the lease."""

    @abstractmethod
    async def count_failed_since(self, since: datetime) -> int: ...

    @abstractmethod
    async def list_recent(self, *, limit: int) -> list[RunRecord]:
        """Newest first. A run the schedule skipped leaves no record."""

    @abstractmethod
    async def list_unfinished(self) -> list[RunRecord]:
        """Runs without an end, oldest first: the run in progress and any run a
        killed process left open."""

    @abstractmethod
    async def find_by_id(self, run_id: str) -> OnSuccess[RunRecord]: ...

    @abstractmethod
    async def prune_before(self, before: datetime) -> int:
        """Run and source-run history older than `before`."""

    @abstractmethod
    async def start(self, run_id: str, *, now: datetime) -> None: ...

    @abstractmethod
    async def set_stage(self, run_id: str, stage: str) -> None: ...

    @abstractmethod
    async def finish(
        self,
        run_id: str,
        *,
        now: datetime,
        outcome: RunStatus,
        detail: str | None,
        digest_id: str | None,
    ) -> None: ...


class RunRepository(ImplementsRunRepository):
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    @override
    async def acquire_lease(
        self, holder: str, *, now: datetime, duration: timedelta
    ) -> bool:
        await self._db.execute(
            "INSERT INTO run_lease (name, holder, expires_at) VALUES (?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET holder = excluded.holder, "
            "expires_at = excluded.expires_at WHERE run_lease.expires_at < ?",
            (_PIPELINE_LEASE, holder, to_iso(now + duration), to_iso(now)),
        )

        row = await self._db.fetch_one(
            "SELECT holder FROM run_lease WHERE name = ?", (_PIPELINE_LEASE,)
        )

        return row is not None and str(row["holder"]) == holder

    @override
    async def release_lease(self, holder: str) -> None:
        await self._db.execute(
            "DELETE FROM run_lease WHERE name = ? AND holder = ?",
            (_PIPELINE_LEASE, holder),
        )

    @override
    async def lease(self) -> Lease | None:
        row = await self._db.fetch_one(
            "SELECT holder, expires_at FROM run_lease WHERE name = ?",
            (_PIPELINE_LEASE,),
        )

        if row is None:
            return None

        return Lease(holder=str(row["holder"]), expires_at=from_iso(row["expires_at"]))

    @override
    async def abandon_unfinished(self, *, except_id: str, now: datetime) -> None:
        await self._db.execute(
            "UPDATE runs SET finished_at = ?, outcome = ? "
            "WHERE finished_at IS NULL AND id != ?",
            (to_iso(now), RunStatus.ABANDONED, except_id),
        )

    @override
    async def count_failed_since(self, since: datetime) -> int:
        row = await self._db.fetch_one(
            "SELECT COUNT(*) AS failures FROM runs WHERE started_at >= ? "
            "AND outcome IN (?,?,?)",
            (to_iso(since), *_FAILED_OUTCOMES),
        )

        return 0 if row is None else int(str(row["failures"]))

    @override
    async def list_recent(self, *, limit: int) -> list[RunRecord]:
        rows = await self._db.fetch_all(
            "SELECT * FROM runs ORDER BY started_at DESC, rowid DESC LIMIT ?", (limit,)
        )

        return [_to_record(row) for row in rows]

    @override
    async def list_unfinished(self) -> list[RunRecord]:
        rows = await self._db.fetch_all(
            "SELECT * FROM runs WHERE finished_at IS NULL ORDER BY started_at, rowid"
        )

        return [_to_record(row) for row in rows]

    @override
    async def find_by_id(self, run_id: str) -> OnSuccess[RunRecord]:
        row = await self._db.fetch_one("SELECT * FROM runs WHERE id = ?", (run_id,))

        if row is None:
            return StoreError.NOT_FOUND

        return _to_record(row)

    @override
    async def prune_before(self, before: datetime) -> int:
        runs = await self._db.execute(
            "DELETE FROM runs WHERE started_at < ? AND finished_at IS NOT NULL",
            (to_iso(before),),
        )

        source_runs = await self._db.execute(
            "DELETE FROM source_runs WHERE started_at < ?", (to_iso(before),)
        )

        return runs + source_runs

    @override
    async def start(self, run_id: str, *, now: datetime) -> None:
        await self._db.execute(
            "INSERT INTO runs (id, started_at, stage) VALUES (?,?,?)",
            (run_id, to_iso(now), "started"),
        )

    @override
    async def set_stage(self, run_id: str, stage: str) -> None:
        await self._db.execute(
            "UPDATE runs SET stage = ? WHERE id = ?", (stage, run_id)
        )

    @override
    async def finish(
        self,
        run_id: str,
        *,
        now: datetime,
        outcome: RunStatus,
        detail: str | None,
        digest_id: str | None,
    ) -> None:
        await self._db.execute(
            "UPDATE runs SET finished_at = ?, outcome = ?, detail = ?, digest_id = ? "
            "WHERE id = ?",
            (to_iso(now), outcome, detail, digest_id, run_id),
        )


def _optional(value: object) -> str | None:
    return None if value is None else str(value)


def _to_record(row: Row) -> RunRecord:
    outcome = _optional(row["outcome"])
    finished_at = row["finished_at"]

    return RunRecord(
        id=str(row["id"]),
        started_at=from_iso(row["started_at"]),
        finished_at=None if finished_at is None else from_iso(finished_at),
        stage=str(row["stage"]),
        outcome=None if outcome is None else RunStatus(outcome),
        detail=_optional(row["detail"]),
        digest_id=_optional(row["digest_id"]),
    )
