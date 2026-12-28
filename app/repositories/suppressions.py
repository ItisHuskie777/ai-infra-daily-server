from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum

from app.adapters.database import ImplementsDatabase
from app.repositories._common import placeholders
from app.timestamps import to_iso

_DAY_SECONDS = 86_400.0
_ENDED_HOLDS_AT_ONCE = 100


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
        """For good, that is: a hold stops digests, and leaves a reader the login mail
        they ask for. Takes the address under every key, since a row may be older than
        the last rotation."""

        row = await self._db.fetch_one(
            "SELECT 1 AS found FROM suppressions "  # nosec B608
            f"WHERE email_hmac IN ({placeholders(len(email_hmacs))}) "
            "AND expires_at IS NULL LIMIT 1",
            tuple(email_hmacs),
        )

        return row is not None

    async def add(self, email_hmac: str, reason: SuppressionReason) -> None:
        """For good. The first reason stays, but a complaint replaces any other, and
        every reason replaces a hold."""

        await self._db.execute(
            "INSERT INTO suppressions (email_hmac, reason, created_at) "
            "VALUES (?, ?, app_now()) ON CONFLICT (email_hmac) "
            "DO UPDATE SET reason = excluded.reason, created_at = excluded.created_at, "
            "expires_at = NULL WHERE excluded.reason = 'complaint' "
            "OR suppressions.expires_at IS NOT NULL",
            (email_hmac, reason),
        )

    async def hold(self, email_hmac: str, *, days: int) -> None:
        """No digest for some days. What is suppressed for good stays so. Takes the
        chance to remove holds that are over."""

        await self._db.execute(
            "DELETE FROM suppressions WHERE email_hmac IN "  # nosec B608
            "(SELECT email_hmac FROM suppressions WHERE expires_at <= app_now() "
            f"ORDER BY email_hmac LIMIT ? {self._db.dialect.skip_locked})",
            (_ENDED_HOLDS_AT_ONCE,),
        )

        await self._db.execute(
            "INSERT INTO suppressions (email_hmac, reason, created_at, expires_at) "
            "VALUES (?, ?, app_now(), app_now_plus(?)) ON CONFLICT (email_hmac) "
            "DO UPDATE SET created_at = excluded.created_at, "
            "expires_at = excluded.expires_at "
            "WHERE suppressions.expires_at IS NOT NULL",
            (email_hmac, SuppressionReason.SOFT_BOUNCE, days * _DAY_SECONDS),
        )

    async def end_hold(self, email_hmacs: Sequence[str]) -> None:
        await self._db.execute(
            "DELETE FROM suppressions "  # nosec B608
            f"WHERE email_hmac IN ({placeholders(len(email_hmacs))}) "
            "AND expires_at IS NOT NULL",
            tuple(email_hmacs),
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
