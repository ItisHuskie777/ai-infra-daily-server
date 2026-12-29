from datetime import datetime

from app.adapters.database import ImplementsDatabase
from app.models import Model
from app.timestamps import from_iso


class OutboxMail(Model):
    """The id is the idempotency key."""

    id: str
    kind: str
    email: str
    payload_json: str
    claimed_by: str
    epoch: int
    attempts: int
    refusals: int
    expires_at: datetime


class OutboxSendingRepository:
    """The outbox from the claim to the end of a mail. A change that returns False
    changed nothing: another worker holds the mail, or it is gone."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def claim(
        self, worker: str, *, limit: int, seconds: float
    ) -> list[OutboxMail]:
        """Never a mail whose link has expired. Those the provider refused come last,
        so that nobody waits behind addresses that a stranger made up."""

        rows = await self._db.execute_returning(
            self._db.dialect.claim(
                table="outbox",
                where="state IN ('queued', 'sending') AND available_at <= app_now() "
                "AND expires_at > app_now()",
                order_by="refusals, available_at",
                assignments="state = 'sending', claimed_by = ?, "
                "claim_epoch = claim_epoch + 1, attempts = attempts + 1, "
                "available_at = app_now_plus(?)",
                returning="outbox.id, outbox.kind, outbox.email, outbox.payload_json, "
                "outbox.claimed_by, outbox.claim_epoch, outbox.attempts, "
                "outbox.refusals, outbox.expires_at",
            ),
            (limit, worker, seconds),
        )

        mails = [
            OutboxMail(
                id=str(row["id"]),
                kind=str(row["kind"]),
                email=str(row["email"]),
                payload_json=str(row["payload_json"]),
                claimed_by=str(row["claimed_by"]),
                epoch=int(str(row["claim_epoch"])),
                attempts=int(str(row["attempts"])),
                refusals=int(str(row["refusals"])),
                expires_at=from_iso(row["expires_at"]),
            )
            for row in rows
        ]

        return sorted(mails, key=lambda mail: (mail.refusals, mail.id))

    async def time_if_held(self, mail: OutboxMail) -> datetime | None:
        """The time of the database, or None when another worker has the mail or it is
        gone: a pause drops confirmations."""

        row = await self._db.fetch_one(
            "SELECT app_now() AS now FROM outbox "
            "WHERE id = ? AND claimed_by = ? AND claim_epoch = ?",
            (mail.id, mail.claimed_by, mail.epoch),
        )

        return None if row is None else from_iso(row["now"])

    async def remove(self, mail: OutboxMail) -> bool:
        """The row holds an address and a working link, so it goes at once."""

        changed = await self._db.execute(
            "DELETE FROM outbox WHERE id = ? AND claimed_by = ? AND claim_epoch = ?",
            (mail.id, mail.claimed_by, mail.epoch),
        )

        return changed == 1

    async def fail(self, mail: OutboxMail) -> bool:
        changed = await self._db.execute(
            "UPDATE outbox SET state = 'failed', claimed_by = NULL "
            "WHERE id = ? AND claimed_by = ? AND claim_epoch = ?",
            (mail.id, mail.claimed_by, mail.epoch),
        )

        return changed == 1

    async def release(
        self, mail: OutboxMail, *, delay_seconds: float, was_refused: bool = False
    ) -> bool:
        """To be asked again under the same key. An accepted mail whose answer was lost
        is then not sent twice."""

        changed = await self._db.execute(
            "UPDATE outbox SET state = 'queued', claimed_by = NULL, "
            "available_at = app_now_plus(?), refusals = refusals + ? "
            "WHERE id = ? AND claimed_by = ? AND claim_epoch = ?",
            (
                delay_seconds,
                int(was_refused),
                mail.id,
                mail.claimed_by,
                mail.epoch,
            ),
        )

        return changed == 1

    async def purge(self, *, keep_seconds: float) -> int:
        """Mails whose link has expired, and failed ones after the time given."""

        return await self._db.execute(
            "DELETE FROM outbox WHERE expires_at <= app_now() "
            "OR created_at <= app_now_plus(?)",
            (-keep_seconds,),
        )
