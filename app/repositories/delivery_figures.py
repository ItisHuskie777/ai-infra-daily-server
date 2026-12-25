from datetime import UTC
from datetime import datetime

from app.adapters.database import ImplementsDatabase
from app.models import Model
from app.timestamps import from_iso
from app.timestamps import to_iso


class Waiting(Model):
    count: int
    oldest_at: datetime | None


class NewestEdition(Model):
    published_at: datetime
    entry_count: int


class FinishedRun(Model):
    id: str
    finished_at: datetime
    outcome: str
    detail: str | None


class SendingRecord(Model):
    """What the provider reported on the last digests sent."""

    sends: int
    bounces: int
    complaints: int


def _time(value: object) -> datetime | None:
    return None if value is None else from_iso(value)


class DeliveryFigures:
    """Figures over many rows, for the metrics and for the automatic pause."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def open_deliveries(self) -> dict[str, int]:
        """Two queries, each on an index of open rows: a count over all deliveries
        would read a month of them."""

        rows = await self._db.fetch_all(
            "SELECT state, COUNT(*) AS deliveries FROM deliveries "
            "WHERE state IN ('queued', 'claimed', 'built') GROUP BY state"
        )

        counts = {str(row["state"]): int(str(row["deliveries"])) for row in rows}

        sending = await self._db.fetch_one(
            "SELECT COUNT(*) AS deliveries FROM send_batches b "
            "JOIN deliveries d ON d.batch_id = b.id "
            "WHERE b.state IN ('pending', 'sending') AND d.state = 'sending'"
        )

        counts["sending"] = 0 if sending is None else int(str(sending["deliveries"]))

        return counts

    async def oldest_claimable(self) -> datetime | None:
        row = await self._db.fetch_one(
            "SELECT MIN(available_at) AS oldest FROM deliveries "
            "WHERE state IN ('queued', 'claimed', 'built') "
            "AND available_at <= app_now()"
        )

        return None if row is None else _time(row["oldest"])

    async def waiting_mail(self) -> Waiting:
        row = await self._db.fetch_one(
            "SELECT COUNT(*) AS mails, MIN(created_at) AS oldest FROM outbox "
            "WHERE state IN ('queued', 'sending')"
        )

        assert row is not None

        return Waiting(count=int(str(row["mails"])), oldest_at=_time(row["oldest"]))

    async def newest_edition(self) -> NewestEdition | None:
        row = await self._db.fetch_one(
            "SELECT published_at, entry_count FROM editions "
            "WHERE state = 'published' AND published_at IS NOT NULL "
            "ORDER BY published_at DESC LIMIT 1"
        )

        if row is None:
            return None

        return NewestEdition(
            published_at=from_iso(row["published_at"]),
            entry_count=int(str(row["entry_count"])),
        )

    async def last_publication(self) -> datetime | None:
        row = await self._db.fetch_one(
            "SELECT MAX(finished_at) AS finished FROM runs "
            "WHERE kind = 'content' AND outcome = 'published'"
        )

        return None if row is None else _time(row["finished"])

    async def last_maintenance(self) -> datetime | None:
        row = await self._db.fetch_one(
            "SELECT MAX(finished_at) AS finished FROM runs "
            "WHERE kind = 'maintain' AND outcome = 'succeeded'"
        )

        return None if row is None else _time(row["finished"])

    async def installed_at(self) -> datetime | None:
        """When the first migration ran. The engines write that time in their own ways,
        and SQLite leaves out that it is in UTC."""

        row = await self._db.fetch_one(
            "SELECT MIN(applied_at) AS installed FROM schema_migrations"
        )

        moment = None if row is None else _time(row["installed"])

        if moment is None or moment.tzinfo is not None:
            return moment

        return moment.replace(tzinfo=UTC)

    async def content_runs_after(self, moment: datetime) -> list[FinishedRun]:
        """The runs that finished after the moment, the oldest first."""

        rows = await self._db.fetch_all(
            "SELECT id, finished_at, outcome, detail FROM runs "
            "WHERE kind = 'content' AND outcome IS NOT NULL AND finished_at > ? "
            "ORDER BY finished_at, id",
            (to_iso(moment),),
        )

        return [FinishedRun.model_validate(dict(row)) for row in rows]

    async def sending_record(self, *, since: datetime, sends: int) -> SendingRecord:
        """Over the last `sends` digests that were sent after the moment. An event that
        came before the delivery had its message id names no delivery; the id does."""

        row = await self._db.fetch_one(
            "WITH batches AS (SELECT id, finished_at FROM send_batches "
            "WHERE state = 'sent' AND finished_at > ? "
            "ORDER BY finished_at DESC LIMIT ?), "
            "recent AS (SELECT d.id, d.user_id, d.provider_message_id FROM batches b "
            "JOIN deliveries d ON d.batch_id = b.id AND d.state = 'sent' "
            "ORDER BY b.finished_at DESC, d.id LIMIT ?), "
            "reported AS (SELECT DISTINCT r.id, e.type FROM recent r "
            "JOIN email_events e ON e.user_id = r.user_id AND (e.delivery_id = r.id "
            "OR e.provider_message_id = r.provider_message_id) "
            "WHERE e.type IN ('hard_bounce', 'complaint')) "
            "SELECT (SELECT COUNT(*) FROM recent) AS sends, "
            "(SELECT COUNT(*) FROM reported WHERE type = 'hard_bounce') AS bounces, "
            "(SELECT COUNT(*) FROM reported WHERE type = 'complaint') AS complaints",
            (to_iso(since), sends, sends),
        )

        assert row is not None

        return SendingRecord(
            sends=int(str(row["sends"])),
            bounces=int(str(row["bounces"])),
            complaints=int(str(row["complaints"])),
        )
