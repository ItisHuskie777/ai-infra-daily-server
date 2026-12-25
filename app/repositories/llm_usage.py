from abc import ABC
from abc import abstractmethod
from datetime import date
from typing import override

from app.adapters.database import ImplementsDatabase


class ImplementsLlmUsageRepository(ABC):
    @abstractmethod
    async def spent(self, day: date) -> int: ...

    @abstractmethod
    async def add(self, day: date, tokens: int) -> int:
        """Returns the total of the day, with what other processes added."""


class LlmUsageRepository(ImplementsLlmUsageRepository):
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    @override
    async def spent(self, day: date) -> int:
        row = await self._db.fetch_one(
            "SELECT tokens FROM llm_usage WHERE day = ?", (day.isoformat(),)
        )

        return 0 if row is None else int(str(row["tokens"]))

    @override
    async def add(self, day: date, tokens: int) -> int:
        rows = await self._db.execute_returning(
            "INSERT INTO llm_usage (day, tokens) VALUES (?, ?) "
            "ON CONFLICT (day) DO UPDATE SET tokens = llm_usage.tokens + "
            "excluded.tokens RETURNING tokens",
            (day.isoformat(), tokens),
        )

        return int(str(rows[0]["tokens"]))
