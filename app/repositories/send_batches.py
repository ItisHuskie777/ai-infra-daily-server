from collections.abc import Sequence
from datetime import datetime

from app.adapters.database import ImplementsDatabase
from app.adapters.database import Row
from app.models import Model
from app.timestamps import from_iso
from app.timestamps import to_iso

_COLUMNS = (
    "send_batches.id, send_batches.state, send_batches.attempts, "
    "send_batches.claimed_by, send_batches.claim_epoch, "
    "send_batches.payload_sha256, send_batches.payload, send_batches.created_at"
)
# The operator hides the state from the planner, for the reason `state_in` gives.
_HELD = "id = ? AND claimed_by = ? AND claim_epoch = ? AND state || '' = ?"
_CLAIMABLE = "state IN ('pending', 'sending') AND available_at <= app_now()"
# Batches that must not be asked for: the provider may have forgotten the key, or no
# digest in them is still in time. The parameter is the time such a key was made.
_IS_OVER = (
    "(created_at <= ? OR NOT EXISTS (SELECT 1 FROM deliveries d "
    "WHERE d.batch_id = send_batches.id AND d.state = 'sending' "
    "AND d.expires_at > app_now()))"
)


class SendBatch(Model):
    """`pending` has never been asked of the provider. `sending` has been, or was about
    to be, so what became of it may be unknown. The id is the idempotency key."""

    id: str
    state: str
    attempts: int
    claimed_by: str
    epoch: int
    payload_sha256: str | None
    payload: bytes | None
    created_at: datetime


def _batch(row: Row) -> SendBatch:
    payload = row["payload"]

    return SendBatch(
        id=str(row["id"]),
        state=str(row["state"]),
        attempts=int(str(row["attempts"])),
        claimed_by=str(row["claimed_by"]),
        epoch=int(str(row["claim_epoch"])),
        payload_sha256=(
            None if row["payload_sha256"] is None else str(row["payload_sha256"])
        ),
        payload=payload if isinstance(payload, bytes) else None,
        created_at=from_iso(row["created_at"]),
    )


class SendBatchRepository:
    """Batches are claimed and fenced as deliveries are. A change that returns False
    changed nothing, because the batch is held by another worker or has ended."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def create_sending(
        self, batch_id: str, *, worker: str, seconds: float, payload_sha256: str
    ) -> SendBatch:
        """Held by the worker, which asks the provider as soon as this is stored."""

        (row,) = await self._db.execute_returning(
            "INSERT INTO send_batches (id, state, attempts, claim_epoch, claimed_by, "  # nosec B608
            "available_at, payload_sha256, created_at) "
            "VALUES (?, 'sending', 1, 1, ?, app_now_plus(?), ?, app_now()) "
            f"RETURNING {_COLUMNS}",
            (batch_id, worker, seconds, payload_sha256),
        )

        return _batch(row)

    async def create_pending(self, batch_ids: Sequence[str]) -> None:
        await self._db.execute_many(
            "INSERT INTO send_batches (id, state, available_at, created_at) "
            "VALUES (?, 'pending', app_now(), app_now())",
            [(batch_id,) for batch_id in batch_ids],
        )

    async def create_again(
        self, batch: SendBatch, batch_id: str, *, delay_seconds: float
    ) -> None:
        """A new key for a message that was refused under the key of `batch`. It is as
        old as that, and has its attempts."""

        await self._db.execute(
            "INSERT INTO send_batches (id, state, attempts, available_at, created_at) "
            "VALUES (?, 'pending', ?, app_now_plus(?), ?)",
            (batch_id, batch.attempts, delay_seconds, to_iso(batch.created_at)),
        )

    async def find(self, batch_id: str) -> SendBatch | None:
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM send_batches WHERE id = ?",  # nosec B608
            (batch_id,),
        )

        return None if row is None else _batch(row)

    async def next_size(self, *, created_after: datetime) -> int:
        """The messages of the batch that `claim` would take first; 0 without one."""

        row = await self._db.fetch_one(
            "SELECT (SELECT COUNT(*) FROM deliveries d "  # nosec B608
            "WHERE d.batch_id = send_batches.id AND d.state = 'sending') AS messages "
            f"FROM send_batches WHERE {_CLAIMABLE} AND NOT {_IS_OVER} "
            "ORDER BY available_at LIMIT 1",
            (to_iso(created_after),),
        )

        return 0 if row is None else int(str(row["messages"]))

    async def claim(
        self, worker: str, *, limit: int, seconds: float, created_after: datetime
    ) -> list[SendBatch]:
        """The state stays, since it says whether the provider may have been asked.
        What `claim_unresolved` takes is never among them."""

        return await self._claim(
            worker,
            limit=limit,
            seconds=seconds,
            condition=f"NOT {_IS_OVER}",
            created=created_after,
        )

    async def claim_unresolved(
        self, worker: str, *, limit: int, seconds: float, created_by: datetime
    ) -> list[SendBatch]:
        """Batches that must not be asked for again."""

        return await self._claim(
            worker,
            limit=limit,
            seconds=seconds,
            condition=_IS_OVER,
            created=created_by,
        )

    async def lock(self, batch: SendBatch) -> bool:
        """MUST come first in an `atomic` block that changes the deliveries of the
        batch, and the block MUST change nothing when this is False."""

        return await self._change(batch, "state = state", ())

    async def start(self, batch: SendBatch, *, payload_sha256: str) -> bool:
        return await self._change(
            batch, "state = 'sending', payload_sha256 = ?", (payload_sha256,)
        )

    async def retry_later(
        self, batch: SendBatch, *, payload: bytes, delay_seconds: float, error: str
    ) -> bool:
        """The payload is kept from the first unclear outcome on, so that every repeat
        is the same whatever is deployed in between."""

        return await self._change(
            batch,
            "payload = COALESCE(payload, ?), claimed_by = NULL, "
            "available_at = app_now_plus(?), error = ?",
            (payload, delay_seconds, error),
        )

    async def release(self, batch: SendBatch, *, delay_seconds: float) -> bool:
        """For a batch that was claimed and could not be worked on."""

        return await self._change(
            batch, "claimed_by = NULL, available_at = app_now_plus(?)", (delay_seconds,)
        )

    async def finish(self, batch: SendBatch, *, state: str, error: str | None) -> bool:
        return await self._change(
            batch,
            "state = ?, error = ?, payload = NULL, claimed_by = NULL, "
            "finished_at = app_now()",
            (state, error),
        )

    async def waits_for_a_hold(self, batch: SendBatch) -> bool:
        """Whether an operator holds the edition of the batch, and may release it."""

        row = await self._db.fetch_one(
            "SELECT 1 AS found FROM deliveries d "
            "JOIN editions e ON e.id = d.edition_id "
            "WHERE d.batch_id = ? AND e.state = 'held' LIMIT 1",
            (batch.id,),
        )

        return row is not None

    async def forget_deleted_readers(self) -> int:
        """Drops the stored messages of batches with a reader whose account is deleted.
        The others are rendered again from what their deliveries say."""

        return await self._db.execute(
            "UPDATE send_batches SET payload = NULL "
            "WHERE state IN ('pending', 'sending') AND payload IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM deliveries d JOIN users u ON u.id = d.user_id "
            "WHERE d.batch_id = send_batches.id AND u.email IS NULL)"
        )

    async def messages_since(self, moment: datetime) -> int:
        """Digests handed to the provider in batches made since the moment, the ones on
        their way included."""

        row = await self._db.fetch_one(
            "SELECT COUNT(*) AS messages FROM send_batches b "
            "JOIN deliveries d ON d.batch_id = b.id WHERE b.created_at >= ? "
            "AND d.state IN ('sending', 'sent', 'unknown')",
            (to_iso(moment),),
        )

        return 0 if row is None else int(str(row["messages"]))

    async def _claim(
        self,
        worker: str,
        *,
        limit: int,
        seconds: float,
        condition: str,
        created: datetime,
    ) -> list[SendBatch]:
        rows = await self._db.execute_returning(
            self._db.dialect.claim(
                table="send_batches",
                where=f"{_CLAIMABLE} AND {condition}",
                order_by="available_at",
                assignments="claimed_by = ?, claim_epoch = claim_epoch + 1, "
                "attempts = attempts + 1, available_at = app_now_plus(?)",
                returning=_COLUMNS,
            ),
            (to_iso(created), limit, worker, seconds),
        )

        return [_batch(row) for row in rows]

    async def _change(
        self, batch: SendBatch, assignments: str, params: Sequence[object]
    ) -> bool:
        changed = await self._db.execute(
            f"UPDATE send_batches SET {assignments} WHERE {_HELD}",  # nosec B608
            (*params, batch.id, batch.claimed_by, batch.epoch, batch.state),
        )

        return changed == 1
