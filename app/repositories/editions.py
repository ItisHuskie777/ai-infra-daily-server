from abc import ABC
from abc import abstractmethod
from datetime import datetime
from datetime import timedelta
from typing import override

from app.adapters.database import ImplementsDatabase
from app.edition_signals import EntrySignals
from app.models import DigestSection
from app.models import Model
from app.models import Topic
from app.repositories import withdrawals
from app.repositories._common import to_iso
from app.repositories._common import to_json
from app.repositories.system_flags import SystemFlag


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
    html_fragment: str
    text_fragment: str
    title_key: str


class EditionDraft(Model):
    id: str
    run_id: str
    entries: tuple[EditionEntry, ...]
    # The entries that tell much the same story, each pair once and in id order.
    pairs: tuple[tuple[str, str], ...]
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
    async def entry_counts_since(self, since: datetime) -> list[int]:
        """Of the editions that were published and not revoked."""


class EditionRepository(ImplementsEditionRepository):
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    @override
    async def save_draft(self, draft: EditionDraft) -> None:
        await self._db.execute(
            "INSERT INTO editions (id, run_id, state, created_at, entry_count, "
            "stats_json) VALUES (?, ?, 'draft', app_now(), ?, ?)",
            (draft.id, draft.run_id, len(draft.entries), to_json(draft.stats)),
        )

        await self._db.execute_many(
            "INSERT INTO edition_entries (edition_id, event_id, signature, "
            "summary_signature, section, rank, score, topics_json, item_ids_json, "
            "signals_json, html_fragment, text_fragment, title_key) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [_values(draft.id, entry) for entry in draft.entries],
        )

        await self._db.execute_many(
            "INSERT INTO edition_pairs (edition_id, event_a, event_b) VALUES (?,?,?)",
            [(draft.id, first, second) for first, second in draft.pairs],
        )

    @override
    async def delete_drafts(self) -> int:
        return await self._db.execute("DELETE FROM editions WHERE state = 'draft'")

    @override
    async def refuse(self, edition_id: str) -> None:
        await self._db.execute(
            "UPDATE editions SET state = 'gated' WHERE id = ? AND state = 'draft'",
            (edition_id,),
        )

    @override
    async def publish(self, edition_id: str, *, hold: timedelta) -> bool:
        await withdrawals.turn_marks(
            self._db,
            await withdrawals.wrongly_marked(
                self._db, await withdrawals.entries_of(self._db, edition_id)
            ),
        )

        changed = await self._db.execute(
            "UPDATE editions SET state = 'published', published_at = app_now(), "
            "released_at = app_now_plus(?) WHERE id = ? AND state = 'draft' "
            "AND NOT EXISTS (SELECT 1 FROM system_flags WHERE name = ? AND value = 1)",
            (hold.total_seconds(), edition_id, SystemFlag.PUBLISH_PAUSED),
        )

        return changed == 1

    @override
    async def entry_counts_since(self, since: datetime) -> list[int]:
        rows = await self._db.fetch_all(
            "SELECT entry_count FROM editions "
            "WHERE state IN ('published', 'held') AND published_at >= ?",
            (to_iso(since),),
        )

        return [int(str(row["entry_count"])) for row in rows]


def _values(edition_id: str, entry: EditionEntry) -> tuple[object, ...]:
    return (
        edition_id,
        entry.event_id,
        entry.signature,
        entry.summary_signature,
        entry.section,
        entry.rank,
        entry.score,
        to_json(entry.topics),
        to_json(entry.item_ids),
        entry.signals.model_dump_json(),
        entry.html_fragment,
        entry.text_fragment,
        entry.title_key,
    )
