from abc import ABC
from abc import abstractmethod
from typing import override

from pydantic import TypeAdapter

from app.adapters.database import ImplementsDatabase
from app.models import Model

_GROUPS = TypeAdapter(tuple[tuple[str, ...], ...])
_LATEST = "latest"


class PoolReview(Model):
    # Of the entries that were reviewed.
    fingerprint: str
    # Event ids; the events of a group are one story.
    same_story: tuple[tuple[str, ...], ...]


class ImplementsPoolReviewRepository(ABC):
    @abstractmethod
    async def latest(self) -> PoolReview | None: ...

    @abstractmethod
    async def replace(self, review: PoolReview) -> None: ...


class PoolReviewRepository(ImplementsPoolReviewRepository):
    """The last review only: an older one is of a pool that will not come back."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    @override
    async def latest(self) -> PoolReview | None:
        row = await self._db.fetch_one(
            "SELECT fingerprint, same_story_json FROM pool_reviews WHERE id = ?",
            (_LATEST,),
        )

        if row is None:
            return None

        return PoolReview(
            fingerprint=str(row["fingerprint"]),
            same_story=_GROUPS.validate_json(str(row["same_story_json"])),
        )

    @override
    async def replace(self, review: PoolReview) -> None:
        await self._db.execute(
            "INSERT INTO pool_reviews (id, fingerprint, same_story_json, reviewed_at) "
            "VALUES (?, ?, ?, app_now()) ON CONFLICT (id) DO UPDATE SET "
            "fingerprint = excluded.fingerprint, "
            "same_story_json = excluded.same_story_json, "
            "reviewed_at = excluded.reviewed_at",
            (
                _LATEST,
                review.fingerprint,
                _GROUPS.dump_json(review.same_story).decode(),
            ),
        )
