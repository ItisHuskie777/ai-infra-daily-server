from abc import ABC
from abc import abstractmethod
from collections.abc import Sequence
from datetime import datetime
from typing import override

from app.adapters.database import ImplementsDatabase
from app.models import Model
from app.repositories._common import from_iso
from app.repositories._common import id_lists
from app.repositories._common import placeholders
from app.repositories._common import to_iso


class StoryVerdict(Model):
    """Whether the later of two events that are alike tells something new. With one id
    twice it is about what that event has gained until then."""

    earlier_id: str
    later_id: str
    is_new: bool
    judged_at: datetime


class ImplementsStoryVerdictRepository(ABC):
    @abstractmethod
    async def about(self, later_ids: Sequence[str]) -> list[StoryVerdict]: ...

    @abstractmethod
    async def save(self, verdicts: Sequence[StoryVerdict]) -> None: ...


class StoryVerdictRepository(ImplementsStoryVerdictRepository):
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    @override
    async def about(self, later_ids: Sequence[str]) -> list[StoryVerdict]:
        found: list[StoryVerdict] = []

        for chunk in id_lists(later_ids):
            rows = await self._db.fetch_all(
                "SELECT earlier_id, later_id, is_new, judged_at "  # nosec B608
                "FROM story_verdicts "
                f"WHERE later_id IN ({placeholders(len(chunk))})",
                chunk,
            )

            found.extend(
                StoryVerdict(
                    earlier_id=str(row["earlier_id"]),
                    later_id=str(row["later_id"]),
                    is_new=row["is_new"] == 1,
                    judged_at=from_iso(row["judged_at"]),
                )
                for row in rows
            )

        return found

    @override
    async def save(self, verdicts: Sequence[StoryVerdict]) -> None:
        await self._db.execute_many(
            "INSERT INTO story_verdicts (later_id, earlier_id, is_new, judged_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (later_id, earlier_id) DO UPDATE SET "
            "is_new = excluded.is_new, judged_at = excluded.judged_at",
            [
                (one.later_id, one.earlier_id, int(one.is_new), to_iso(one.judged_at))
                for one in verdicts
            ],
        )
