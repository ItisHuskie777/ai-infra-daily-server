from collections.abc import Sequence
from datetime import datetime

from app.adapters.database import ImplementsDatabase
from app.models import Model
from app.repositories import _common
from app.timestamps import from_iso
from app.timestamps import to_iso

_ENDED = "state IN ('sent', 'skipped', 'failed', 'unknown', 'expired', 'cancelled')"
# The two parts are the partial indexes of the open rows, so no part of a month of
# deliveries is read.
_EDITIONS_IN_USE = (
    "SELECT edition_id FROM deliveries "
    "WHERE state IN ('queued', 'claimed', 'built') AND edition_id IS NOT NULL "
    "UNION SELECT d.edition_id FROM send_batches b "
    "JOIN deliveries d ON d.batch_id = b.id WHERE b.state IN ('pending', 'sending') "
    "AND d.state = 'sending' AND d.edition_id IS NOT NULL"
)
# For readers outside the canary group the newest edition is the newest released one.
_NEWEST = (
    "COALESCE((SELECT n.id FROM editions n WHERE n.state = 'published' {released}"
    "ORDER BY n.published_at DESC, n.id DESC LIMIT 1), '')"
)
_NEWEST_PUBLISHED = _NEWEST.format(released="")
_NEWEST_RELEASED = _NEWEST.format(released="AND n.released_at <= app_now() ")
# An event that no edition shows and that no content run looks at any more.
_DEAD_EVENT = (
    "events.updated_at < ? AND NOT EXISTS "
    "(SELECT 1 FROM edition_entries e WHERE e.event_id = events.id)"
)
_LOOSE_ITEM = (
    "items.published_at < ? AND items.first_seen_at < ? AND (items.event_id IS NULL "
    f"OR EXISTS (SELECT 1 FROM events WHERE events.id = items.event_id "  # nosec B608
    f"AND {_DEAD_EVENT}))"
)
# A link that can still be used means that the reader is coming back now, and a digest
# on its way needs its reader until the outcome is stored.
_UNUSED_ACCOUNT = (
    "NOT EXISTS (SELECT 1 FROM login_tokens t WHERE t.user_id = users.id "
    "AND t.used_at IS NULL AND t.expires_at > app_now()) "
    "AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.user_id = users.id "
    "AND d.state IN ('queued', 'claimed', 'built', 'sending'))"
)
_LAST_RUN = (
    "COALESCE((SELECT n.id FROM runs n "
    "WHERE n.kind = '{kind}' AND n.outcome = '{outcome}' "
    "ORDER BY n.finished_at DESC, n.id DESC LIMIT 1), '')"
)
_LAST_PUBLICATION = _LAST_RUN.format(kind="content", outcome="published")
_LAST_MAINTENANCE = _LAST_RUN.format(kind="maintain", outcome="succeeded")


class OldItem(Model):
    id: str
    published_at: datetime
    first_seen_at: datetime


class RetentionRepository:
    """What the daily purge removes. Each method is one short transaction over at most
    `limit` rows, or over the readers of one range, and returns how many rows it
    changed. Every condition is asked of the row again when it is deleted, since it may
    have changed after it was chosen.

    Other repositories keep to one table; a purge crosses all of them by nature, since
    whether a row may go depends on the rows that name it."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    # Accounts.

    async def delete_ended_sessions(self, *, idle_since: datetime, limit: int) -> int:
        return await self._delete(
            "sessions",
            "token_hash",
            "(expires_at <= app_now() OR last_seen_at <= ?)",
            (to_iso(idle_since),),
            limit=limit,
        )

    async def delete_expired_login_tokens(self, *, limit: int) -> int:
        return await self._delete(
            "login_tokens", "token_hash", "expires_at <= app_now()", (), limit=limit
        )

    async def delete_rate_limits(self, *, before: datetime, limit: int) -> int:
        return await self._delete(
            "rate_limits",
            "bucket_hmac, window_start",
            "window_start < ?",
            (to_iso(before),),
            limit=limit,
        )

    async def delete_pending_users(self, *, before: datetime, limit: int) -> int:
        return await self._delete_users(
            "status = 'pending' AND created_at < ?", before, limit=limit
        )

    async def delete_unsubscribed_users(self, *, before: datetime, limit: int) -> int:
        """Every change a reader makes to the account sets `updated_at`, so somebody
        who unsubscribed and still uses the settings is not removed."""

        return await self._delete_users(
            "status = 'unsubscribed' AND updated_at < ?", before, limit=limit
        )

    async def delete_deleted_users(self, *, before: datetime, limit: int) -> int:
        return await self._delete_users(
            "status = 'deleted' AND deleted_at < ?", before, limit=limit
        )

    # Deliveries. There is no index on their age: the readers are walked in the order of
    # their ids, and the unique key gives the dates of each.

    async def last_user_of(self, *, after: str, limit: int) -> str | None:
        """The end of the range of the next `limit` users, or None after the last."""

        row = await self._db.fetch_one(
            "SELECT MAX(id) AS last FROM "
            "(SELECT id FROM users WHERE id > ? ORDER BY id LIMIT ?) AS chunk",
            (after, limit),
        )

        return None if row is None or row["last"] is None else str(row["last"])

    async def delete_deliveries(
        self, *, after: str, last: str, before_date: str
    ) -> int:
        return await self._db.execute(
            "DELETE FROM deliveries WHERE user_id > ? AND user_id <= ? "  # nosec B608
            f"AND local_date < ? AND {_ENDED}",
            (after, last, before_date),
        )

    async def clear_placements(self, *, after: str, last: str, before_date: str) -> int:
        return await self._db.execute(
            "UPDATE deliveries SET placements_json = NULL "  # nosec B608
            "WHERE user_id > ? AND user_id <= ? AND local_date < ? "
            f"AND placements_json IS NOT NULL AND {_ENDED}",
            (after, last, before_date),
        )

    async def delete_deliveries_of_deleted_users(self, *, limit: int) -> int:
        """A deletion leaves the digest that was with the provider at that moment."""

        return await self._delete(
            "deliveries",
            "id",
            f"user_id IN (SELECT id FROM users WHERE status = 'deleted') AND {_ENDED}",  # nosec B608
            (),
            limit=limit,
        )

    async def delete_send_batches(self, *, before: datetime, limit: int) -> int:
        return await self._delete(
            "send_batches",
            "id",
            "state IN ('sent', 'failed', 'unknown', 'dissolved') AND created_at < ? "
            "AND NOT EXISTS "
            "(SELECT 1 FROM deliveries d WHERE d.batch_id = send_batches.id)",
            (to_iso(before),),
            limit=limit,
        )

    async def clear_payloads(self, *, before: datetime) -> int:
        """The delivery workers do this too, but for when none runs."""

        return await self._db.execute(
            "UPDATE send_batches SET payload = NULL "
            "WHERE state IN ('pending', 'sending') AND payload IS NOT NULL "
            "AND (created_at < ? OR EXISTS "
            "(SELECT 1 FROM deliveries d JOIN users u ON u.id = d.user_id "
            "WHERE d.batch_id = send_batches.id AND u.status = 'deleted'))",
            (to_iso(before),),
        )

    async def delete_ended_holds(self) -> int:
        """In one statement, since its role may not read the hash that is the key."""

        return await self._db.execute(
            "DELETE FROM suppressions WHERE expires_at <= app_now()"
        )

    async def delete_email_events(self, *, before: datetime, limit: int) -> int:
        return await self._delete(
            "email_events", "id", "created_at < ?", (to_iso(before),), limit=limit
        )

    # Content.

    async def delete_editions(self, *, before: datetime, limit: int) -> int:
        """The entries and pairs go with an edition, so the limit is a small one."""

        return await self._delete(
            "editions",
            "id",
            "COALESCE(published_at, created_at) < ? "  # nosec B608
            f"AND id <> {_NEWEST_PUBLISHED} AND id <> {_NEWEST_RELEASED} "
            f"AND id NOT IN ({_EDITIONS_IN_USE})",
            (to_iso(before),),
            limit=limit,
        )

    async def delete_event_summaries(self, *, before: datetime, limit: int) -> int:
        """The digests of an edition are compared through these with the ones before."""

        return await self._delete(
            "event_summaries",
            "event_id, signature",
            "created_at < ? AND NOT EXISTS (SELECT 1 FROM edition_entries e "
            "WHERE e.event_id = event_summaries.event_id "
            "AND e.summary_signature = event_summaries.signature)",
            (to_iso(before),),
            limit=limit,
        )

    async def clear_item_texts(self, *, before: datetime, limit: int) -> int:
        """An empty vector, unlike NULL, keeps the item out of the embedding queue. An
        old article that was found today keeps its text for as long as a new one."""

        condition = (
            "published_at < ? AND first_seen_at < ? "
            "AND (text <> '' OR comments_json <> '[]' OR embedding IS NULL "
            "OR length(embedding) > 0)"
        )

        params = (to_iso(before), to_iso(before))

        return await self._db.execute(
            "UPDATE items SET text = '', comments_json = '[]', embedding = ? "  # nosec B608
            f"WHERE id IN (SELECT id FROM items WHERE {condition} LIMIT ?) "
            f"AND {condition}",
            (b"", *params, limit, *params),
        )

    async def list_loose_items(
        self, *, before: datetime, after: str, limit: int
    ) -> list[OldItem]:
        """In the order of their ids, from the first after `after` on."""

        rows = await self._db.fetch_all(
            "SELECT id, published_at, first_seen_at FROM items "  # nosec B608
            f"WHERE id > ? AND {_LOOSE_ITEM} ORDER BY id LIMIT ?",
            (after, *[to_iso(before)] * 3, limit),
        )

        return [
            OldItem(
                id=str(row["id"]),
                published_at=from_iso(row["published_at"]),
                first_seen_at=from_iso(row["first_seen_at"]),
            )
            for row in rows
        ]

    async def delete_loose_items(self, ids: Sequence[str], *, before: datetime) -> int:
        deleted = 0

        for chunk in _common.id_lists(ids):
            deleted += await self._db.execute(
                "DELETE FROM items "  # nosec B608
                f"WHERE id IN ({_common.placeholders(len(chunk))}) AND {_LOOSE_ITEM}",
                (*chunk, *[to_iso(before)] * 3),
            )

        return deleted

    async def delete_empty_events(self, *, before: datetime, limit: int) -> int:
        return await self._delete(
            "events",
            "id",
            f"{_DEAD_EVENT} "  # nosec B608
            "AND NOT EXISTS (SELECT 1 FROM items i WHERE i.event_id = events.id) "
            "AND NOT EXISTS "
            "(SELECT 1 FROM event_summaries s WHERE s.event_id = events.id)",
            (to_iso(before),),
            limit=limit,
        )

    async def delete_empty_threads(self, *, before: datetime, limit: int) -> int:
        return await self._delete(
            "threads",
            "id",
            "last_seen_at < ? "
            "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.thread_id = threads.id)",
            (to_iso(before),),
            limit=limit,
        )

    # Records.

    async def delete_source_runs(self, *, before: datetime, limit: int) -> int:
        return await self._delete(
            "source_runs", "id", "started_at < ?", (to_iso(before),), limit=limit
        )

    async def delete_runs(self, *, before: datetime, limit: int) -> int:
        """The last publication and the last maintenance that succeeded stay, however
        old: the figures of their age are read from them."""

        return await self._delete(
            "runs",
            "id",
            f"started_at < ? AND id <> {_LAST_PUBLICATION} "  # nosec B608
            f"AND id <> {_LAST_MAINTENANCE}",
            (to_iso(before),),
            limit=limit,
        )

    async def delete_llm_usage(self, *, before_day: str, limit: int) -> int:
        return await self._delete(
            "llm_usage", "day", "day < ?", (before_day,), limit=limit
        )

    async def delete_audit_entries(self, *, before: datetime, limit: int) -> int:
        return await self._delete(
            "audit_log", "id", "created_at < ?", (to_iso(before),), limit=limit
        )

    async def _delete(
        self,
        table: str,
        key: str,
        condition: str,
        params: Sequence[object],
        *,
        limit: int,
    ) -> int:
        return await self._db.execute(
            f"DELETE FROM {table} WHERE ({key}) IN "  # nosec B608
            f"(SELECT {key} FROM {table} WHERE {condition} LIMIT ?) AND {condition}",
            (*params, limit, *params),
        )

    async def _delete_users(
        self, condition: str, before: datetime, *, limit: int
    ) -> int:
        """Whatever changes the rows of a user locks the user first. With the locks
        taken, the second statement sees all that others have stored, such as the
        confirmation of a moment ago. A user somebody else has locked is left for
        tomorrow, so nobody waits for the purge and it waits for nobody."""

        whole = f"{condition} AND {_UNUSED_ACCOUNT}"
        moment = to_iso(before)

        async with self._db.atomic():
            rows = await self._db.fetch_all(
                f"SELECT id FROM users WHERE {whole} ORDER BY id LIMIT ? "  # nosec B608
                f"{self._db.dialect.skip_locked}",
                (moment, limit),
            )

            deleted = 0

            for ids in _common.id_lists([str(row["id"]) for row in rows]):
                deleted += await self._db.execute(
                    "DELETE FROM users "  # nosec B608
                    f"WHERE id IN ({_common.placeholders(len(ids))}) AND {whole}",
                    (*ids, moment),
                )

        return deleted
