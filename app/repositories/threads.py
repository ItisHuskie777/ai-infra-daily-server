from abc import ABC
from abc import abstractmethod
from collections.abc import Sequence
from datetime import datetime
from typing import override

from app.adapters.database import ImplementsDatabase
from app.adapters.database import Row
from app.models import Thread
from app.repositories._common import StoreError
from app.repositories._common import from_iso
from app.repositories._common import id_lists
from app.repositories._common import placeholders
from app.repositories._common import to_iso
from app.result import OnSuccess


class ImplementsThreadRepository(ABC):
    @abstractmethod
    async def create(self, thread: Thread) -> None: ...

    @abstractmethod
    async def update(self, thread: Thread) -> None: ...

    @abstractmethod
    async def find_by_id(self, thread_id: str) -> OnSuccess[Thread]: ...

    @abstractmethod
    async def find_many(self, thread_ids: Sequence[str]) -> dict[str, Thread]: ...

    @abstractmethod
    async def list_active(self, *, since: datetime) -> list[Thread]: ...


class ThreadRepository(ImplementsThreadRepository):
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    @override
    async def create(self, thread: Thread) -> None:
        await self._db.execute(
            "INSERT INTO threads (id, title, first_seen_at, last_seen_at, day_count) "
            "VALUES (?,?,?,?,?)",
            (
                thread.id,
                thread.title,
                to_iso(thread.first_seen_at),
                to_iso(thread.last_seen_at),
                thread.day_count,
            ),
        )

    @override
    async def update(self, thread: Thread) -> None:
        await self._db.execute(
            "UPDATE threads SET title = ?, last_seen_at = ?, day_count = ? "
            "WHERE id = ?",
            (thread.title, to_iso(thread.last_seen_at), thread.day_count, thread.id),
        )

    @override
    async def find_by_id(self, thread_id: str) -> OnSuccess[Thread]:
        row = await self._db.fetch_one(
            "SELECT * FROM threads WHERE id = ?", (thread_id,)
        )

        if row is None:
            return StoreError.NOT_FOUND

        return _to_thread(row)

    @override
    async def find_many(self, thread_ids: Sequence[str]) -> dict[str, Thread]:
        found: dict[str, Thread] = {}

        for chunk in id_lists(thread_ids):
            rows = await self._db.fetch_all(
                "SELECT * FROM threads "  # nosec B608  # Question marks only.
                f"WHERE id IN ({placeholders(len(chunk))})",
                chunk,
            )

            found.update((str(row["id"]), _to_thread(row)) for row in rows)

        return found

    @override
    async def list_active(self, *, since: datetime) -> list[Thread]:
        rows = await self._db.fetch_all(
            "SELECT * FROM threads WHERE last_seen_at >= ? "
            "ORDER BY last_seen_at DESC, id",
            (to_iso(since),),
        )

        return [_to_thread(row) for row in rows]


def _to_thread(row: Row) -> Thread:
    return Thread(
        id=str(row["id"]),
        title=str(row["title"]),
        first_seen_at=from_iso(row["first_seen_at"]),
        last_seen_at=from_iso(row["last_seen_at"]),
        day_count=int(str(row["day_count"])),
    )
