from app.adapters.database import ImplementsDatabase


class ReaderInterestRepository:
    """The interests of the readers who get digests, without who they are."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def page(self, *, after: str, limit: int) -> list[tuple[str, str]]:
        """User id and interests as JSON, from the first user after `after` on."""

        rows = await self._db.fetch_all(
            "SELECT id, interests_json FROM users "
            "WHERE status = 'active' AND id > ? ORDER BY id LIMIT ?",
            (after, limit),
        )

        return [(str(row["id"]), str(row["interests_json"])) for row in rows]
