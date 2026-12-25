from abc import ABC
from abc import abstractmethod
from collections.abc import Sequence
from typing import override

from app.adapters.database import ImplementsDatabase
from app.adapters.database import Row
from app.models import Model
from app.repositories import _common


class EntrySources(Model):
    """What an entry of an edition was made of: the items it shows now and those its
    text was written from, which can be an earlier set."""

    edition_id: str
    event_id: str
    item_ids: frozenset[str]
    is_unpublished: bool


class HeldBackItems(Model):
    # Of events that an operator has withdrawn.
    withdrawn: frozenset[str]
    # Of sources that are switched off.
    switched_off: frozenset[str]

    @property
    def every(self) -> frozenset[str]:
        return self.withdrawn | self.switched_off


class ImplementsWithdrawalRepository(ABC):
    """What the content run has to leave out. It reads the marks and never makes one."""

    @abstractmethod
    async def event_ids(self) -> frozenset[str]: ...

    @abstractmethod
    async def held_back(self, item_ids: Sequence[str]) -> HeldBackItems:
        """The ones of `item_ids` that no entry may show or be written from."""


class WithdrawalRepository(ImplementsWithdrawalRepository):
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    @override
    async def event_ids(self) -> frozenset[str]:
        rows = await self._db.fetch_all("SELECT event_id FROM withdrawn_events")

        return frozenset(str(row["event_id"]) for row in rows)

    @override
    async def held_back(self, item_ids: Sequence[str]) -> HeldBackItems:
        withdrawn: set[str] = set()
        switched_off: set[str] = set()

        for ids in _common.id_lists(item_ids):
            rows = await self._db.fetch_all(
                "SELECT i.id, w.event_id AS withdrawn, s.enabled FROM items i "  # nosec B608
                "JOIN sources s ON s.id = i.source_id "
                "LEFT JOIN withdrawn_events w ON w.event_id = i.event_id "
                f"WHERE i.id IN ({_common.placeholders(len(ids))})",
                ids,
            )

            withdrawn.update(
                str(row["id"]) for row in rows if row["withdrawn"] is not None
            )

            switched_off.update(str(row["id"]) for row in rows if row["enabled"] == 0)

        return HeldBackItems(
            withdrawn=frozenset(withdrawn), switched_off=frozenset(switched_off)
        )


async def entries_of(
    db: ImplementsDatabase, edition_id: str | None = None
) -> list[EntrySources]:
    """Of one edition, or of every edition that is kept."""

    condition, params = (
        ("", ()) if edition_id is None else ("WHERE e.edition_id = ?", (edition_id,))
    )

    rows = await db.fetch_all(
        "SELECT e.edition_id, e.event_id, e.unpublished, e.item_ids_json, "  # nosec B608
        "s.item_ids_json AS text_item_ids_json FROM edition_entries e "
        "LEFT JOIN event_summaries s "
        f"ON s.event_id = e.event_id AND s.signature = e.summary_signature {condition}",
        params,
    )

    return [
        EntrySources(
            edition_id=str(row["edition_id"]),
            event_id=str(row["event_id"]),
            item_ids=_ids(row, "item_ids_json") | _ids(row, "text_item_ids_json"),
            is_unpublished=row["unpublished"] == 1,
        )
        for row in rows
    ]


async def wrongly_marked(
    db: ImplementsDatabase, entries: Sequence[EntrySources]
) -> list[EntrySources]:
    """The entries whose mark is not what `withdrawn_events` says. An entry is taken
    out when its event is withdrawn, or when it has an item of an event that is."""

    events = await WithdrawalRepository(db).event_ids()

    rows = await db.fetch_all(
        "SELECT i.id FROM items i JOIN withdrawn_events w ON w.event_id = i.event_id"
    )

    items = frozenset(str(row["id"]) for row in rows)

    return [
        entry
        for entry in entries
        if entry.is_unpublished
        != (entry.event_id in events or not entry.item_ids.isdisjoint(items))
    ]


async def turn_marks(db: ImplementsDatabase, entries: Sequence[EntrySources]) -> None:
    await db.execute_many(
        "UPDATE edition_entries SET unpublished = ? "
        "WHERE edition_id = ? AND event_id = ?",
        [
            (int(not entry.is_unpublished), entry.edition_id, entry.event_id)
            for entry in entries
        ],
    )


def _ids(row: Row, column: str) -> frozenset[str]:
    value = row[column]
    # The summary of an old entry can be gone.
    found = None if value is None else _common.from_json(value)

    return frozenset(map(str, found)) if isinstance(found, list) else frozenset()
