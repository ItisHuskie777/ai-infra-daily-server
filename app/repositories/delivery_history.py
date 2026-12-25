from datetime import datetime

from app.adapters.database import ImplementsDatabase
from app.models import Model
from app.repositories._common import from_iso
from app.repositories._common import state_in


class PastDelivery(Model):
    local_date: str
    state: str
    subject: str | None
    due_at: datetime
    finished_at: datetime | None


class DeliveryHistoryRepository:
    """What an account needs of the deliveries, which the delivery workers own."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def list_recent(self, user_id: str, *, limit: int) -> list[PastDelivery]:
        rows = await self._db.fetch_all(
            "SELECT local_date, state, subject, due_at, finished_at FROM deliveries "
            "WHERE user_id = ? ORDER BY local_date DESC LIMIT ?",
            (user_id, limit),
        )

        return [
            PastDelivery(
                local_date=str(row["local_date"]),
                state=str(row["state"]),
                subject=None if row["subject"] is None else str(row["subject"]),
                due_at=from_iso(row["due_at"]),
                finished_at=None
                if row["finished_at"] is None
                else from_iso(row["finished_at"]),
            )
            for row in rows
        ]

    async def cancel_open(self, user_id: str) -> int:
        """A digest that is already with the provider cannot be called back."""

        return await self._db.execute(
            "UPDATE deliveries SET state = 'cancelled', finished_at = app_now() "  # nosec B608
            f"WHERE user_id = ? AND {state_in('queued', 'claimed', 'built')}",
            (user_id,),
        )

    async def belongs_to(self, delivery_id: str, *, user_id: str) -> bool:
        row = await self._db.fetch_one(
            "SELECT 1 AS found FROM deliveries WHERE id = ? AND user_id = ?",
            (delivery_id, user_id),
        )

        return row is not None

    async def find_by_message(self, message_id: str, *, user_id: str) -> str | None:
        """Goes through the user, since the message id has no index."""

        row = await self._db.fetch_one(
            "SELECT id FROM deliveries WHERE user_id = ? AND provider_message_id = ?",
            (user_id, message_id),
        )

        return None if row is None else str(row["id"])
