from datetime import timedelta

from app.adapters.database import ImplementsDatabase


class EditionRulesRepository:
    """What holds for every edition, whatever the content run is configured to do. On
    PostgreSQL only the role of the operators may change it."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def min_hold(self) -> timedelta:
        row = await self._db.fetch_one("SELECT min_hold_seconds FROM edition_rules")
        # The baseline adds the one row, and nothing may delete it.
        assert row is not None

        return timedelta(seconds=int(str(row["min_hold_seconds"])))

    async def set_min_hold(self, hold: timedelta) -> None:
        await self._db.execute(
            "UPDATE edition_rules SET min_hold_seconds = ?",
            (int(hold.total_seconds()),),
        )
