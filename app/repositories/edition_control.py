from collections.abc import Sequence
from typing import override

from app.adapters.database import ImplementsDatabase
from app.repositories import _common
from app.repositories import leases
from app.repositories import withdrawals
from app.repositories.deliveries import DeliveryRepository
from app.repositories.withdrawals import EntrySources
from app.repositories.withdrawals import WithdrawalRepository
from app.result import OnSuccess
from app.result import ServiceError


class EditionControlError(ServiceError):
    NOT_FOUND = "not_found"
    # It is there, and its state does not allow the change.
    WRONG_STATE = "wrong_state"

    @override
    def service(self) -> str:
        return "edition_control"


class EditionControl:
    """What an operator does to an edition or to an event. Digests that were built with
    it and not yet handed to the provider are built again.

    The caller opens the `atomic` block and writes its audit entry in it, so there is
    no change without an entry.

    NOTE: Locks are taken in one order: the lease of the content run, the editions by
    id, the deliveries by id. A worker that opens a batch locks its edition first and
    asks for the marks then, so a batch comes before a change or sees it."""

    __slots__ = ("_db", "_deliveries")

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db
        self._deliveries = DeliveryRepository(db)

    async def hold(self, edition_id: str) -> OnSuccess[None]:
        return await self._withdraw(edition_id, before=("published",), after="held")

    async def release(self, edition_id: str) -> OnSuccess[None]:
        changed = await self._change(edition_id, before=("held",), after="published")

        return None if changed else await self._refusal(edition_id)

    async def revoke(self, edition_id: str) -> OnSuccess[None]:
        return await self._withdraw(
            edition_id, before=("published", "held"), after="revoked"
        )

    async def unpublish_event(self, event_id: str) -> OnSuccess[tuple[str, ...]]:
        """Takes the event out of every edition, made or to be made. An entry can join
        several events that tell one story; the events that shared one with this event
        are withdrawn with it. Returns the ids of all, this one first."""

        await leases.stop_content_writes(self._db)

        if not await self._is_event(event_id):
            return EditionControlError.NOT_FOUND

        entries = await withdrawals.entries_of(self._db)
        others = await self._told_with(event_id, entries)

        await self._db.execute_many(
            "INSERT INTO withdrawn_events (event_id, withdrawn_with, withdrawn_at) "
            "VALUES (?, ?, app_now()) ON CONFLICT DO NOTHING",
            [(withdrawn, event_id) for withdrawn in (event_id, *others)],
        )

        await self._mark(entries)

        return event_id, *others

    async def republish_event(self, event_id: str) -> OnSuccess[tuple[str, ...]]:
        """Undoes `unpublish_event`, for the events that were withdrawn with this one
        too, unless another named event keeps them out. Editions that are still in use
        have the event again."""

        await leases.stop_content_writes(self._db)

        rows = await self._db.execute_returning(
            "DELETE FROM withdrawn_events WHERE event_id = ? OR withdrawn_with = ? "
            "RETURNING event_id",
            (event_id, event_id),
        )

        if len(rows) == 0:
            return (
                EditionControlError.WRONG_STATE
                if await self._is_event(event_id)
                else EditionControlError.NOT_FOUND
            )

        await self._mark(await withdrawals.entries_of(self._db))
        still = await WithdrawalRepository(self._db).event_ids()

        return tuple(sorted({str(row["event_id"]) for row in rows} - still))

    async def still_withdrawn(self, event_id: str) -> tuple[str, ...]:
        """The events an operator named that still keep an entry of this event out of
        the editions, since it tells the same story."""

        told_with = await self._told_with(
            event_id, await withdrawals.entries_of(self._db)
        )

        named: set[str] = set()

        for ids in _common.id_lists(told_with):
            rows = await self._db.fetch_all(
                "SELECT DISTINCT withdrawn_with FROM withdrawn_events "  # nosec B608
                f"WHERE event_id IN ({_common.placeholders(len(ids))})",
                ids,
            )

            named.update(str(row["withdrawn_with"]) for row in rows)

        return tuple(sorted(named))

    async def _is_event(self, event_id: str) -> bool:
        found = await self._db.fetch_one(
            "SELECT 1 AS found FROM events WHERE id = ?", (event_id,)
        )

        return found is not None

    async def _told_with(
        self, event_id: str, entries: Sequence[EntrySources]
    ) -> list[str]:
        rows = await self._db.fetch_all(
            "SELECT id FROM items WHERE event_id = ?", (event_id,)
        )

        own = frozenset(str(row["id"]) for row in rows)

        shared = [
            entry
            for entry in entries
            if entry.event_id == event_id or not entry.item_ids.isdisjoint(own)
        ]

        found = {entry.event_id for entry in shared}

        for ids in _common.id_lists(
            sorted({item_id for entry in shared for item_id in entry.item_ids})
        ):
            rows = await self._db.fetch_all(
                "SELECT DISTINCT event_id FROM items "  # nosec B608
                f"WHERE id IN ({_common.placeholders(len(ids))}) "
                "AND event_id IS NOT NULL",
                ids,
            )

            found.update(str(row["event_id"]) for row in rows)

        return sorted(found - {event_id})

    async def _mark(self, entries: Sequence[EntrySources]) -> None:
        wrong = await withdrawals.wrongly_marked(self._db, entries)
        editions = sorted({entry.edition_id for entry in wrong})

        for edition_id in editions:
            await self._db.execute(
                "UPDATE editions SET state = state WHERE id = ?", (edition_id,)
            )

        await withdrawals.turn_marks(self._db, wrong)

        if editions:
            await self._deliveries.take_back_built(editions)

    async def _withdraw(
        self, edition_id: str, *, before: Sequence[str], after: str
    ) -> OnSuccess[None]:
        if not await self._change(edition_id, before=before, after=after):
            return await self._refusal(edition_id)

        await self._deliveries.take_back_built([edition_id])

        return None

    async def _change(
        self, edition_id: str, *, before: Sequence[str], after: str
    ) -> bool:
        changed = await self._db.execute(
            "UPDATE editions SET state = ? WHERE id = ? "  # nosec B608
            f"AND state IN ({_common.placeholders(len(before))})",
            (after, edition_id, *before),
        )

        return changed == 1

    async def _refusal(self, edition_id: str) -> EditionControlError:
        found = await self._db.fetch_one(
            "SELECT 1 AS found FROM editions WHERE id = ?", (edition_id,)
        )

        return (
            EditionControlError.NOT_FOUND
            if found is None
            else EditionControlError.WRONG_STATE
        )
