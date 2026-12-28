from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum

from app.adapters.database import ImplementsDatabase
from app.repositories._common import placeholders
from app.timestamps import to_iso


class SuppressionReason(StrEnum):
    HARD_BOUNCE = "hard_bounce"
    SOFT_BOUNCE = "soft_bounce"
    COMPLAINT = "complaint"
    INVALID_ADDRESS = "invalid_address"
    MANUAL = "manual"


class SuppressionRepository:
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def is_suppressed(self, email_hmacs: Sequence[str]) -> bool:
        """Takes the address under every key, since a row may be older than the last
        rotation."""

        row = await self._db.fetch_one(
            "SELECT 1 AS found FROM suppressions "  # nosec B608
            f"WHERE email_hmac IN ({placeholders(len(email_hmacs))}) LIMIT 1",
            tuple(email_hmacs),
        )

        return row is not None

    async def add(self, email_hmac: str, reason: SuppressionReason) -> None:
        """The first reason stays, but a complaint replaces any other."""

        await self._db.execute(
            "INSERT INTO suppressions (email_hmac, reason, created_at) "
            "VALUES (?, ?, app_now()) ON CONFLICT (email_hmac) "
            "DO UPDATE SET reason = excluded.reason "
            "WHERE excluded.reason = 'complaint'",
            (email_hmac, reason),
        )

    async def remove(self, email_hmacs: Sequence[str]) -> bool:
        """False when the address was under none of them."""

        removed = await self._db.execute(
            "DELETE FROM suppressions "  # nosec B608
            f"WHERE email_hmac IN ({placeholders(len(email_hmacs))})",
            tuple(email_hmacs),
        )

        return removed > 0

    async def lift(
        self, reason: SuppressionReason, *, since: datetime, until: datetime
    ) -> int:
        """For a fault that suppressed many addresses at once. Returns how many. A
        complaint is what a reader asked for, so the caller MUST NOT name that reason
        without theirs."""

        return await self._db.execute(
            "DELETE FROM suppressions "
            "WHERE reason = ? AND created_at >= ? AND created_at < ?",
            (reason, to_iso(since), to_iso(until)),
        )
