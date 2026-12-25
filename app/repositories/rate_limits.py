from datetime import datetime

from app.adapters.database import ImplementsDatabase
from app.repositories._common import to_iso


class RateLimitRepository:
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def add(self, bucket_hmac: str, *, window: datetime, amount: int) -> int:
        """The count after adding. Inside an `atomic` block it also holds the bucket
        until the block ends, whatever the amount, so requests about one address wait
        for each other."""

        rows = await self._db.execute_returning(
            "INSERT INTO rate_limits (bucket_hmac, window_start, count) "
            "VALUES (?, ?, ?) ON CONFLICT (bucket_hmac, window_start) "
            "DO UPDATE SET count = rate_limits.count + excluded.count RETURNING count",
            (bucket_hmac, to_iso(window), amount),
        )

        return int(str(rows[0]["count"]))

    async def find(self, bucket_hmac: str, *, window: datetime) -> int:
        """The count so far. It holds nothing and waits for nobody."""

        row = await self._db.fetch_one(
            "SELECT count FROM rate_limits WHERE bucket_hmac = ? AND window_start = ?",
            (bucket_hmac, to_iso(window)),
        )

        return 0 if row is None else int(str(row["count"]))
