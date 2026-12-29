from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta
from typing import assert_never

from app.adapters.database import ImplementsDatabase
from app.adapters.database import Row
from app.models import Model
from app.models import PairRelation
from app.repositories import _common
from app.timestamps import readable


class EditionHead(Model):
    id: str
    published_at: datetime
    released_at: datetime


class StoredEntry(Model):
    """A row of an edition as it is, with its JSON unread."""

    event_id: str
    summary_signature: str
    section: str
    topics_json: str
    item_ids_json: str
    signals_json: str
    view_json: str
    title_key: str


class StoredEdition(Model):
    head: EditionHead
    entries: tuple[StoredEntry, ...]
    # The entries that are alike, of which one mail shows one.
    pairs: tuple[tuple[str, str], ...]
    # An entry, and an event that leaves nothing new in it for a reader who had that
    # one. One of the two can be an event of an earlier edition.
    repeats: tuple[tuple[str, str], ...] = ()
    # An entry, and an event of whose story it tells the next turn.
    continued: tuple[tuple[str, str], ...] = ()


class SummarisedItems(Model):
    event_id: str
    signature: str
    item_ids_json: str
    title_key: str


def _pair(row: Row) -> tuple[str, str]:
    return str(row["event_a"]), str(row["event_b"])


def _head(edition_id: str, row: Row) -> EditionHead | None:
    published_at = readable(row["published_at"])
    released_at = readable(row["released_at"])

    if published_at is None or released_at is None:
        return None

    return EditionHead(
        id=edition_id, published_at=published_at, released_at=released_at
    )


def _repeats_of(row: Row) -> list[tuple[str, str]]:
    first, second = _pair(row)
    relation = PairRelation(str(row["relation"]))

    match relation:
        case PairRelation.REPEAT:
            return [(first, second), (second, first)]
        case PairRelation.CONTINUED:
            return [(first, second)]
        case PairRelation.SIMILAR:
            return []
        case _:
            assert_never(relation)


class EditionReader:
    """Editions as delivery reads them. The rows of a published edition never change,
    but for the state and the `unpublished` marks, which are read on their own."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def published(self, *, limit: int) -> list[EditionHead]:
        """The newest first, without any whose times cannot be read: one such row must
        not stop the digests that are made from the others."""

        rows = await self._db.fetch_all(
            "SELECT id, published_at, released_at FROM editions "
            "WHERE state = 'published' AND published_at IS NOT NULL "
            "AND released_at IS NOT NULL ORDER BY published_at DESC, id DESC LIMIT ?",
            (limit,),
        )

        heads = [_head(str(row["id"]), row) for row in rows]

        return [head for head in heads if head is not None]

    async def least_hold(self) -> timedelta:
        """How long an edition is for the canary readers alone, whatever is urgent. The
        operators set it."""

        row = await self._db.fetch_one("SELECT min_hold_seconds FROM edition_rules")

        return (
            timedelta.max
            if row is None
            else timedelta(seconds=int(str(row["min_hold_seconds"])))
        )

    async def load(self, edition_id: str) -> StoredEdition | None:
        """In any state: a batch that may have been accepted is repeated as it was."""

        row = await self._db.fetch_one(
            "SELECT published_at, released_at FROM editions "
            "WHERE id = ? AND published_at IS NOT NULL AND released_at IS NOT NULL",
            (edition_id,),
        )

        head = None if row is None else _head(edition_id, row)

        if head is None:
            return None

        rows = await self._db.fetch_all(
            "SELECT event_id, summary_signature, section, topics_json, item_ids_json, "
            "signals_json, view_json, title_key FROM edition_entries "
            "WHERE edition_id = ? ORDER BY rank, event_id",
            (edition_id,),
        )

        pairs = await self._db.fetch_all(
            "SELECT event_a, event_b, relation FROM edition_pairs WHERE edition_id = ?",
            (edition_id,),
        )

        return StoredEdition(
            head=head,
            entries=tuple(StoredEntry.model_validate(dict(row)) for row in rows),
            pairs=tuple(_pair(row) for row in pairs),
            repeats=tuple(told for row in pairs for told in _repeats_of(row)),
            continued=tuple(
                (later, earlier)
                for row in pairs
                if row["relation"] == PairRelation.CONTINUED
                for earlier, later in [_pair(row)]
            ),
        )

    async def unpublished_events(self, edition_id: str) -> frozenset[str]:
        rows = await self._db.fetch_all(
            "SELECT event_id FROM edition_entries "
            "WHERE edition_id = ? AND unpublished = 1",
            (edition_id,),
        )

        return frozenset(str(row["event_id"]) for row in rows)

    async def lock_published(self, edition_id: str) -> bool:
        """MUST be called in an `atomic` block. Until its end nobody can hold, revoke
        or change the edition. False when the edition is not published."""

        # An update that changes no value takes the row lock on both engines. The role
        # of the workers needs the right to change the column for it, so it is one that
        # nothing reads: with a right on `state`, a worker could end a hold.
        matched = await self._db.execute(
            "UPDATE editions SET run_id = run_id WHERE id = ? AND state = 'published'",
            (edition_id,),
        )

        return matched == 1

    async def summarised_items(self, event_ids: Sequence[str]) -> list[SummarisedItems]:
        """What every stored summary of the events was written from."""

        found: list[SummarisedItems] = []

        for ids in _common.id_lists(event_ids):
            rows = await self._db.fetch_all(
                "SELECT event_id, signature, item_ids_json, title_key "  # nosec B608
                "FROM event_summaries "
                f"WHERE event_id IN ({_common.placeholders(len(ids))})",
                ids,
            )

            found.extend(SummarisedItems.model_validate(dict(row)) for row in rows)

        return found
