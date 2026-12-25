from app.adapters.database import ImplementsDatabase


class SchemaVersionRepository:
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def current(self) -> int:
        """The number at the start of the newest applied migration file; 0 for none."""

        row = await self._db.fetch_one(
            "SELECT MAX(name) AS name FROM schema_migrations"
        )

        number = "" if row is None else str(row["name"] or "").partition("_")[0]

        return int(number) if number.isdecimal() else 0
