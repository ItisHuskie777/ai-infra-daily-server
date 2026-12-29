from abc import ABC
from abc import abstractmethod
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from typing import NamedTuple
from typing import override

from app.adapters.database import ImplementsDatabase
from app.adapters.database import Row
from app.models import Event
from app.models import EventScore
from app.models import EventWithItems
from app.repositories._common import StoreError
from app.repositories._common import from_iso
from app.repositories._common import id_lists
from app.repositories._common import placeholders
from app.repositories._common import to_iso
from app.repositories.items import ImplementsItemRepository
from app.repositories.items import to_vector
from app.result import OnSuccess
from app.vectors import Vector

# NOTE: The security scanner flags every statement built with an f-string (B608). The
# ones marked below put only a list of question marks or a constant into the text.


class Report(NamedTuple):
    """What one source says at one address."""

    source_id: str
    # As the feed writes it.
    published_at: datetime
    first_seen_at: datetime
    # The one whose news it is, and not somebody who reports on it.
    is_by_owner: bool


class ToldEvent(NamedTuple):
    """An event as the search for repeated stories needs it."""

    event_id: str
    vector: Vector
    created_at: datetime
    source_ids: frozenset[str]
    # Comments, when nobody has reported it.
    reports: tuple[Report, ...]
    # None when no text of it was written before this run.
    first_told_at: datetime | None = None


class ImplementsEventRepository(ABC):
    @abstractmethod
    async def create(self, event: Event) -> None: ...

    @abstractmethod
    async def update(self, event: Event) -> None: ...

    @abstractmethod
    async def scores(self, event_ids: Sequence[str]) -> dict[str, EventScore]: ...

    @abstractmethod
    async def save_scores(self, scores: Mapping[str, EventScore]) -> None: ...

    @abstractmethod
    async def creation_times(self, event_ids: Sequence[str]) -> dict[str, datetime]: ...

    @abstractmethod
    async def find_by_id(self, event_id: str) -> OnSuccess[EventWithItems]: ...

    @abstractmethod
    async def list_updated_since(self, since: datetime) -> list[EventWithItems]: ...

    @abstractmethod
    async def centroid_vectors(self, event_ids: Sequence[str]) -> dict[str, Vector]:
        """Of the item each event was built around. An event whose item has no vector
        any more is left out."""

    @abstractmethod
    async def told_since(self, since: datetime) -> list[ToldEvent]:
        """The events with a text written since then: all that a digest since then can
        have shown."""

    @abstractmethod
    async def gained_since(self, since: datetime) -> list[str]:
        """The events made since then that have reports from after their first text."""

    @abstractmethod
    async def latest_thread_vectors(self, *, seen_since: datetime) -> dict[str, Vector]:
        """By active thread: the vector of its latest event."""

    @abstractmethod
    async def find_many(self, event_ids: Sequence[str]) -> dict[str, Event]: ...

    @abstractmethod
    async def list_by_thread(self, thread_id: str) -> list[EventWithItems]: ...


class EventRepository(ImplementsEventRepository):
    __slots__ = ("_db", "_items")

    def __init__(self, db: ImplementsDatabase, items: ImplementsItemRepository) -> None:
        self._db = db
        self._items = items

    @override
    async def create(self, event: Event) -> None:
        await self._db.execute(
            "INSERT INTO events (id, thread_id, title, created_at, updated_at, "
            "centroid_item_id) VALUES (?,?,?,?,?,?)",
            (
                event.id,
                event.thread_id,
                event.title,
                to_iso(event.created_at),
                to_iso(event.updated_at),
                event.centroid_item_id,
            ),
        )

    @override
    async def update(self, event: Event) -> None:
        await self._db.execute(
            "UPDATE events SET thread_id = ?, title = ?, updated_at = ?, "
            "centroid_item_id = ? WHERE id = ?",
            (
                event.thread_id,
                event.title,
                to_iso(event.updated_at),
                event.centroid_item_id,
                event.id,
            ),
        )

    @override
    async def scores(self, event_ids: Sequence[str]) -> dict[str, EventScore]:
        if len(event_ids) == 0:
            return {}

        found: dict[str, EventScore] = {}

        for chunk in id_lists(event_ids):
            rows = await self._db.fetch_all(
                "SELECT id, score_json FROM events WHERE score_json IS NOT NULL "  # nosec B608
                f"AND id IN ({placeholders(len(chunk))})",
                chunk,
            )

            found.update(
                (str(row["id"]), EventScore.model_validate_json(str(row["score_json"])))
                for row in rows
            )

        return found

    @override
    async def save_scores(self, scores: Mapping[str, EventScore]) -> None:
        await self._db.execute_many(
            "UPDATE events SET score_json = ? WHERE id = ?",
            [(score.model_dump_json(), event_id) for event_id, score in scores.items()],
        )

    @override
    async def creation_times(self, event_ids: Sequence[str]) -> dict[str, datetime]:
        if len(event_ids) == 0:
            return {}

        found: dict[str, datetime] = {}

        for chunk in id_lists(event_ids):
            rows = await self._db.fetch_all(
                "SELECT id, created_at FROM events "  # nosec B608
                f"WHERE id IN ({placeholders(len(chunk))})",
                chunk,
            )

            found.update((str(row["id"]), from_iso(row["created_at"])) for row in rows)

        return found

    @override
    async def find_by_id(self, event_id: str) -> OnSuccess[EventWithItems]:
        row = await self._db.fetch_one("SELECT * FROM events WHERE id = ?", (event_id,))

        if row is None:
            return StoreError.NOT_FOUND

        return await self._with_items(row)

    @override
    async def list_updated_since(self, since: datetime) -> list[EventWithItems]:
        rows = await self._db.fetch_all(
            "SELECT * FROM events WHERE updated_at >= ? ORDER BY updated_at DESC, id",
            (to_iso(since),),
        )

        return await self._all_with_items(rows)

    @override
    async def centroid_vectors(self, event_ids: Sequence[str]) -> dict[str, Vector]:
        found: dict[str, Vector] = {}

        for chunk in id_lists(event_ids):
            rows = await self._db.fetch_all(
                "SELECT e.id, i.embedding FROM events e "  # nosec B608
                "JOIN items i ON i.id = e.centroid_item_id "
                f"WHERE e.id IN ({placeholders(len(chunk))}) "
                "AND length(i.embedding) > 0",
                chunk,
            )

            found.update((str(row["id"]), to_vector(row["embedding"])) for row in rows)

        return found

    @override
    async def told_since(self, since: datetime) -> list[ToldEvent]:
        told = (
            "WITH told AS MATERIALIZED (SELECT event_id, MIN(created_at) AS told_at "
            "FROM event_summaries WHERE created_at >= ? GROUP BY event_id) "
        )

        vectors = await self._db.fetch_all(
            f"{told} SELECT e.id, e.created_at, told.told_at, i.embedding FROM told "  # nosec B608
            "JOIN events e ON e.id = told.event_id "
            "JOIN items i ON i.id = e.centroid_item_id "
            "WHERE length(i.embedding) > 0 ORDER BY e.id",
            (to_iso(since),),
        )

        members = await self._db.fetch_all(
            f"{told} SELECT i.event_id, i.source_id, i.canonical_url, "  # nosec B608
            "CASE WHEN i.kind IN ('primary', 'media') THEN 1 ELSE 0 END AS is_report, "
            "MAX(CASE WHEN i.kind = 'primary' THEN 1 ELSE 0 END) AS is_by_owner, "
            "MIN(i.published_at) AS first, MIN(i.first_seen_at) AS seen "
            "FROM told JOIN items i ON i.event_id = told.event_id "
            "GROUP BY i.event_id, i.source_id, i.canonical_url, is_report "
            "ORDER BY is_report DESC, first, i.source_id",
            (to_iso(since),),
        )

        by_event: dict[str, list[Row]] = {}

        for row in members:
            by_event.setdefault(str(row["event_id"]), []).append(row)

        return [
            _to_told(row, by_event[str(row["id"])])
            for row in vectors
            if str(row["id"]) in by_event
        ]

    @override
    async def gained_since(self, since: datetime) -> list[str]:
        rows = await self._db.fetch_all(
            "SELECT DISTINCT i.event_id FROM ("
            "SELECT s.event_id, MIN(s.created_at) AS told_at FROM events e "
            "JOIN event_summaries s ON s.event_id = e.id WHERE e.created_at >= ? "
            "GROUP BY s.event_id) told "
            "JOIN items i ON i.event_id = told.event_id "
            "WHERE i.first_seen_at > told.told_at AND i.kind IN ('primary', 'media') "
            "ORDER BY i.event_id",
            (to_iso(since),),
        )

        return [str(row["event_id"]) for row in rows]

    @override
    async def latest_thread_vectors(self, *, seen_since: datetime) -> dict[str, Vector]:
        rows = await self._db.fetch_all(
            "SELECT latest.thread_id, i.embedding FROM ("
            "SELECT e.thread_id, e.centroid_item_id, ROW_NUMBER() OVER ("
            "PARTITION BY e.thread_id ORDER BY e.updated_at DESC, e.created_at, e.id"
            ") AS place FROM threads t JOIN events e ON e.thread_id = t.id "
            "WHERE t.last_seen_at >= ?) latest "
            "JOIN items i ON i.id = latest.centroid_item_id "
            "WHERE latest.place = 1 AND length(i.embedding) > 0",
            (to_iso(seen_since),),
        )

        return {str(row["thread_id"]): to_vector(row["embedding"]) for row in rows}

    @override
    async def find_many(self, event_ids: Sequence[str]) -> dict[str, Event]:
        found: dict[str, Event] = {}

        for chunk in id_lists(event_ids):
            rows = await self._db.fetch_all(
                "SELECT * FROM events "  # nosec B608
                f"WHERE id IN ({placeholders(len(chunk))})",
                chunk,
            )

            found.update((str(row["id"]), _to_event(row)) for row in rows)

        return found

    @override
    async def list_by_thread(self, thread_id: str) -> list[EventWithItems]:
        rows = await self._db.fetch_all(
            "SELECT * FROM events WHERE thread_id = ? ORDER BY created_at, id",
            (thread_id,),
        )

        return await self._all_with_items(rows)

    async def _all_with_items(self, rows: Sequence[Row]) -> list[EventWithItems]:
        items = await self._items.list_by_events([str(row["id"]) for row in rows])

        return [
            EventWithItems(
                **_to_event(row).model_dump(),
                items=tuple(items.get(str(row["id"]), ())),
            )
            for row in rows
        ]

    async def _with_items(self, row: Row) -> EventWithItems:
        event = _to_event(row)
        items = await self._items.list_by_event(event.id)

        return EventWithItems(**event.model_dump(), items=tuple(items))


def _to_told(event: Row, members: Sequence[Row]) -> ToldEvent:
    reports = [row for row in members if row["is_report"] == 1] or members

    return ToldEvent(
        event_id=str(event["id"]),
        vector=to_vector(event["embedding"]),
        created_at=from_iso(event["created_at"]),
        # Of each address the first that reported it.
        source_ids=frozenset(
            {
                str(row["canonical_url"]): str(row["source_id"])
                for row in reversed(members)
            }.values()
        ),
        reports=tuple(
            Report(
                source_id=str(row["source_id"]),
                published_at=from_iso(row["first"]),
                first_seen_at=from_iso(row["seen"]),
                is_by_owner=row["is_by_owner"] == 1,
            )
            for row in reports
        ),
        first_told_at=from_iso(event["told_at"]),
    )


def _to_event(row: Row) -> Event:
    return Event(
        id=str(row["id"]),
        thread_id=None if row["thread_id"] is None else str(row["thread_id"]),
        title=str(row["title"]),
        created_at=from_iso(row["created_at"]),
        updated_at=from_iso(row["updated_at"]),
        centroid_item_id=None
        if row["centroid_item_id"] is None
        else str(row["centroid_item_id"]),
    )
