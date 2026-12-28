from abc import ABC
from abc import abstractmethod
from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta
from typing import NamedTuple
from typing import override

from pydantic import BaseModel

from app.adapters.database import ImplementsDatabase
from app.edition_signals import EntrySignals
from app.models import DigestSection
from app.models import EntryView
from app.models import Model
from app.models import Topic
from app.repositories import withdrawals
from app.repositories._common import placeholders
from app.repositories._common import to_iso
from app.repositories._common import to_json
from app.repositories.system_flags import SystemFlag

_ENTRY_COLUMNS = (
    "event_id",
    "signature",
    "summary_signature",
    "section",
    "rank",
    "score",
    "topics_json",
    "item_ids_json",
    "signals_json",
    "view_json",
    "title_key",
)


class _Stats(BaseModel):
    """What is read again of `stats_json`."""

    items: int = 0


class EditionEntry(Model):
    event_id: str
    # Of the items the entry has now; the text may be of an earlier set.
    signature: str
    summary_signature: str
    section: DigestSection
    # From 1, over the whole edition.
    rank: int
    score: float
    topics: tuple[Topic, ...]
    item_ids: tuple[str, ...]
    signals: EntrySignals
    view: EntryView
    title_key: str


class EditionPair(NamedTuple):
    """Two events that are alike. One mail shows one of them."""

    event_a: str
    event_b: str
    # Who has had one has had the other. Then one of them can be of an earlier edition.
    is_repeat: bool


class EditionSize(Model):
    entries: int
    items: int


class EditionDraft(Model):
    id: str
    run_id: str
    entries: tuple[EditionEntry, ...]
    # Each pair once, and in id order inside it.
    pairs: tuple[EditionPair, ...]
    stats: dict[str, object]


class ImplementsEditionRepository(ABC):
    """Writes an edition up to the moment it is published. Every write MUST be in a
    block that `LeaseRepository.fence` opened."""

    @abstractmethod
    async def save_draft(self, draft: EditionDraft) -> None: ...

    @abstractmethod
    async def delete_drafts(self) -> int:
        """Those of runs that ended before their edition was decided on."""

    @abstractmethod
    async def refuse(self, edition_id: str) -> None:
        """A draft that did not pass the gate."""

    @abstractmethod
    async def publish(self, edition_id: str, *, hold: timedelta) -> bool:
        """False, and no change, while publishing is paused. Canary readers get the
        edition at once and the others after `hold`. An entry with something that was
        withdrawn while the edition was made is taken out first."""

    @abstractmethod
    async def sizes_since(self, since: datetime) -> list[EditionSize]:
        """Of the editions made since then, but for those an operator revoked."""


class EditionRepository(ImplementsEditionRepository):
    """NOTE: On PostgreSQL the role of the content run has no right to write an edition.
    Functions of the migration do it, and hold to the rules whoever calls them. SQLite
    has neither, so there the same is written out."""

    __slots__ = ("_db", "_has_functions")

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db
        self._has_functions = db.dialect.name == "postgres"

    async def _call(self, function: str, *params: object) -> object:
        marks = placeholders(len(params))

        rows = await self._db.execute_returning(
            f"SELECT {function}({marks}) AS result",  # nosec B608  # Constants only.
            params,
        )

        return rows[0]["result"]

    @override
    async def save_draft(self, draft: EditionDraft) -> None:
        entries = [_values(entry) for entry in draft.entries]

        if self._has_functions:
            await self._call("write_draft", _document(draft, entries))

            return

        await self._db.execute(
            "INSERT INTO editions (id, run_id, state, created_at, entry_count, "
            "stats_json) VALUES (?, ?, 'draft', app_now(), ?, ?)",
            (draft.id, draft.run_id, len(entries), to_json(draft.stats)),
        )

        await self._db.execute_many(
            f"INSERT INTO edition_entries (edition_id, {', '.join(_ENTRY_COLUMNS)}) "  # nosec B608
            f"VALUES (?, {placeholders(len(_ENTRY_COLUMNS))})",
            [(draft.id, *values) for values in entries],
        )

        await self._db.execute_many(
            "INSERT INTO edition_pairs (edition_id, event_a, event_b, is_repeat) "
            "VALUES (?,?,?,?)",
            [(draft.id, a, b, int(is_repeat)) for a, b, is_repeat in draft.pairs],
        )

    @override
    async def delete_drafts(self) -> int:
        if self._has_functions:
            return int(str(await self._call("delete_drafts")))

        return await self._db.execute("DELETE FROM editions WHERE state = 'draft'")

    @override
    async def refuse(self, edition_id: str) -> None:
        if self._has_functions:
            await self._call("refuse_edition", edition_id)

            return

        await self._db.execute(
            "UPDATE editions SET state = 'gated' WHERE id = ? AND state = 'draft'",
            (edition_id,),
        )

    @override
    async def publish(self, edition_id: str, *, hold: timedelta) -> bool:
        if self._has_functions:
            seconds = hold.total_seconds()

            return await self._call("publish_edition", edition_id, seconds) is True

        await withdrawals.turn_marks(
            self._db,
            await withdrawals.wrongly_marked(
                self._db, await withdrawals.entries_of(self._db, edition_id)
            ),
        )

        changed = await self._db.execute(
            "UPDATE editions SET state = 'published', published_at = app_now(), "
            "released_at = app_now_plus(MAX(?, "
            "(SELECT min_hold_seconds FROM edition_rules))) "
            "WHERE id = ? AND state = 'draft' "
            "AND NOT EXISTS (SELECT 1 FROM system_flags WHERE name = ? AND value = 1)",
            (hold.total_seconds(), edition_id, SystemFlag.PUBLISH_PAUSED),
        )

        return changed == 1

    @override
    async def sizes_since(self, since: datetime) -> list[EditionSize]:
        rows = await self._db.fetch_all(
            "SELECT entry_count, stats_json FROM editions "
            "WHERE state IN ('published', 'held', 'gated') AND created_at >= ?",
            (to_iso(since),),
        )

        return [
            EditionSize(
                entries=int(str(row["entry_count"])),
                items=_Stats.model_validate_json(str(row["stats_json"])).items,
            )
            for row in rows
        ]


def _values(entry: EditionEntry) -> tuple[object, ...]:
    """In the order of `_ENTRY_COLUMNS`."""

    return (
        entry.event_id,
        entry.signature,
        entry.summary_signature,
        entry.section,
        entry.rank,
        entry.score,
        to_json(entry.topics),
        to_json(entry.item_ids),
        entry.signals.model_dump_json(),
        entry.view.model_dump_json(),
        entry.title_key,
    )


def _document(draft: EditionDraft, entries: Sequence[tuple[object, ...]]) -> str:
    return to_json(
        {
            "id": draft.id,
            "run_id": draft.run_id,
            "stats_json": to_json(draft.stats),
            "entries": [
                dict(zip(_ENTRY_COLUMNS, values, strict=True)) for values in entries
            ],
            "pairs": [
                {"event_a": a, "event_b": b, "is_repeat": int(is_repeat)}
                for a, b, is_repeat in draft.pairs
            ],
        }
    )
