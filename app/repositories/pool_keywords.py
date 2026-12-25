from abc import ABC
from abc import abstractmethod
from collections.abc import Sequence
from typing import override

from app.adapters.database import ImplementsDatabase


class ImplementsPoolKeywordRepository(ABC):
    """The keywords that enough readers share, counted by `aid maintain`. They say what
    readers care about: they are matched here and never logged or sent to the model."""

    @abstractmethod
    async def most_common(self, *, limit: int) -> list[str]: ...


class PoolKeywordRepository(ImplementsPoolKeywordRepository):
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    @override
    async def most_common(self, *, limit: int) -> list[str]:
        rows = await self._db.fetch_all(
            "SELECT keyword FROM pool_keywords ORDER BY users DESC, keyword LIMIT ?",
            (limit,),
        )

        return [str(row["keyword"]) for row in rows]

    async def replace(self, keywords: Sequence[tuple[str, int]]) -> None:
        """Each with the number of readers who have it. Only the maintenance calls
        this, which is why it is not part of what the content run may use."""

        async with self._db.atomic():
            await self._db.execute("DELETE FROM pool_keywords")

            await self._db.execute_many(
                "INSERT INTO pool_keywords (keyword, users) VALUES (?, ?)", keywords
            )
