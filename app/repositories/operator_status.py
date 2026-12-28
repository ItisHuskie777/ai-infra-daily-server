from datetime import datetime

from app.adapters.database import ImplementsDatabase
from app.adapters.database import Row
from app.models import Model
from app.repositories._common import from_iso
from app.timestamps import readable

_NEWEST_EDITIONS = 5
_NEWEST_RUNS = 5
_NEWEST_DELIVERIES = 7
_NEWEST_EVENTS = 7
_MOST_SOURCES = 20


class EditionLine(Model):
    id: str
    state: str
    created_at: datetime
    # As it is stored, when it is no time that can be read.
    released_at: datetime | str | None
    entry_count: int


class RunLine(Model):
    kind: str
    started_at: datetime
    finished_at: datetime | None
    stage: str
    outcome: str | None


class DeliveryCount(Model):
    local_date: str
    state: str
    # What ended or delays them; None where nothing did.
    error: str | None
    count: int


class QueueCount(Model):
    state: str
    count: int
    oldest_at: datetime


class FailingSource(Model):
    id: str
    failed_at: datetime
    error: str | None


class ReaderDelivery(Model):
    local_date: str
    state: str
    error: str | None
    due_at: datetime
    finished_at: datetime | None
    attempts: int
    batch_id: str | None
    batch_state: str | None


class ReaderEvent(Model):
    type: str
    created_at: datetime


def _time(value: object) -> datetime | None:
    return None if value is None else from_iso(value)


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def _queue(rows: list[Row]) -> list[QueueCount]:
    return [
        QueueCount(
            state=str(row["state"]),
            count=int(str(row["rows"])),
            oldest_at=from_iso(row["oldest"]),
        )
        for row in rows
    ]


class OperatorStatusRepository:
    """What an operator asks first. Only `reader_*` is about one person, and none of it
    holds an address."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def editions(self) -> list[EditionLine]:
        rows = await self._db.fetch_all(
            "SELECT id, state, created_at, released_at, entry_count FROM editions "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (_NEWEST_EDITIONS,),
        )

        return [
            EditionLine(
                id=str(row["id"]),
                state=str(row["state"]),
                created_at=from_iso(row["created_at"]),
                released_at=None
                if row["released_at"] is None
                else readable(row["released_at"]) or str(row["released_at"]),
                entry_count=int(str(row["entry_count"])),
            )
            for row in rows
        ]

    async def runs(self, kind: str) -> list[RunLine]:
        rows = await self._db.fetch_all(
            "SELECT kind, started_at, finished_at, stage, outcome FROM runs "
            "WHERE kind = ? ORDER BY started_at DESC, id DESC LIMIT ?",
            (kind, _NEWEST_RUNS),
        )

        return [
            RunLine(
                kind=str(row["kind"]),
                started_at=from_iso(row["started_at"]),
                finished_at=_time(row["finished_at"]),
                stage=str(row["stage"]),
                outcome=_text(row["outcome"]),
            )
            for row in rows
        ]

    async def deliveries_since(self, local_date: str) -> list[DeliveryCount]:
        """NOTE: Reads every delivery of a month, since no index begins with the date.
        That is a second or two for 50,000 readers, and a person waits for it."""

        rows = await self._db.fetch_all(
            "SELECT local_date, state, error, COUNT(*) AS rows FROM deliveries "
            "WHERE local_date >= ? GROUP BY local_date, state, error "
            "ORDER BY local_date DESC, state, COUNT(*) DESC, error",
            (local_date,),
        )

        return [
            DeliveryCount(
                local_date=str(row["local_date"]),
                state=str(row["state"]),
                error=_text(row["error"]),
                count=int(str(row["rows"])),
            )
            for row in rows
        ]

    async def open_batches(self) -> list[QueueCount]:
        return _queue(
            await self._db.fetch_all(
                "SELECT state, COUNT(*) AS rows, MIN(created_at) AS oldest "
                "FROM send_batches WHERE state IN ('pending', 'sending') "
                "GROUP BY state ORDER BY state"
            )
        )

    async def open_mail(self) -> list[QueueCount]:
        return _queue(
            await self._db.fetch_all(
                "SELECT state, COUNT(*) AS rows, MIN(created_at) AS oldest "
                "FROM outbox WHERE state IN ('queued', 'sending') "
                "GROUP BY state ORDER BY state"
            )
        )

    async def failing_sources(self) -> list[FailingSource]:
        """Those that are read and whose newest run failed."""

        rows = await self._db.fetch_all(
            "SELECT s.id, r.started_at, r.error FROM sources s "
            "JOIN source_runs r ON r.source_id = s.id "
            "WHERE s.enabled = 1 AND r.ok = 0 AND NOT EXISTS ("
            "SELECT 1 FROM source_runs later WHERE later.source_id = s.id "
            "AND (later.started_at > r.started_at "
            "OR (later.started_at = r.started_at AND later.id > r.id))) "
            "ORDER BY s.id LIMIT ?",
            (_MOST_SOURCES,),
        )

        return [
            FailingSource(
                id=str(row["id"]),
                failed_at=from_iso(row["started_at"]),
                error=_text(row["error"]),
            )
            for row in rows
        ]

    async def reader_deliveries(self, user_id: str) -> list[ReaderDelivery]:
        rows = await self._db.fetch_all(
            "SELECT d.local_date, d.state, d.error, d.due_at, d.finished_at, "
            "d.attempts, d.batch_id, b.state AS batch_state FROM deliveries d "
            "LEFT JOIN send_batches b ON b.id = d.batch_id "
            "WHERE d.user_id = ? ORDER BY d.local_date DESC LIMIT ?",
            (user_id, _NEWEST_DELIVERIES),
        )

        return [
            ReaderDelivery(
                local_date=str(row["local_date"]),
                state=str(row["state"]),
                error=_text(row["error"]),
                due_at=from_iso(row["due_at"]),
                finished_at=_time(row["finished_at"]),
                attempts=int(str(row["attempts"])),
                batch_id=_text(row["batch_id"]),
                batch_state=_text(row["batch_state"]),
            )
            for row in rows
        ]

    async def reader_events(self, user_id: str) -> list[ReaderEvent]:
        rows = await self._db.fetch_all(
            "SELECT type, created_at FROM email_events WHERE user_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (user_id, _NEWEST_EVENTS),
        )

        return [
            ReaderEvent(type=str(row["type"]), created_at=from_iso(row["created_at"]))
            for row in rows
        ]
