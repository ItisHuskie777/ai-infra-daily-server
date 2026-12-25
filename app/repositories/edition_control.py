from abc import ABC
from abc import abstractmethod
from collections.abc import Sequence
from typing import override

from app.adapters.database import ImplementsDatabase
from app.repositories import _common
from app.result import OnSuccess
from app.result import ServiceError


class EditionControlError(ServiceError):
    NOT_FOUND = "not_found"
    # The edition is there, and its state does not allow the change.
    WRONG_STATE = "wrong_state"

    @override
    def service(self) -> str:
        return "edition_control"


class ImplementsEditionControl(ABC):
    """What an operator does to an edition. Digests built from it and not yet handed
    to the provider are built again; those being sent keep the bytes they have."""

    @abstractmethod
    async def hold(self, edition_id: str) -> OnSuccess[None]: ...

    @abstractmethod
    async def release(self, edition_id: str) -> OnSuccess[None]: ...

    @abstractmethod
    async def revoke(self, edition_id: str) -> OnSuccess[None]: ...

    @abstractmethod
    async def unpublish_event(
        self, edition_id: str, event_id: str
    ) -> OnSuccess[None]: ...


class EditionControl(ImplementsEditionControl):
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    @override
    async def hold(self, edition_id: str) -> OnSuccess[None]:
        return await self._withdraw(edition_id, before=("published",), after="held")

    @override
    async def release(self, edition_id: str) -> OnSuccess[None]:
        changed = await self._change(edition_id, before=("held",), after="published")

        return None if changed else await self._refusal(edition_id)

    @override
    async def revoke(self, edition_id: str) -> OnSuccess[None]:
        return await self._withdraw(
            edition_id, before=("published", "held"), after="revoked"
        )

    @override
    async def unpublish_event(self, edition_id: str, event_id: str) -> OnSuccess[None]:
        async with self._db.atomic():
            # The row lock makes a batch of this edition that is being opened finish
            # first, and the next one see the change.
            await self._db.execute(
                "UPDATE editions SET state = state WHERE id = ?", (edition_id,)
            )

            changed = await self._db.execute(
                "UPDATE edition_entries SET unpublished = 1 "
                "WHERE edition_id = ? AND event_id = ?",
                (edition_id, event_id),
            )

            if changed == 0:
                return EditionControlError.NOT_FOUND

            await self._take_back_built(edition_id)

        return None

    async def _withdraw(
        self, edition_id: str, *, before: Sequence[str], after: str
    ) -> OnSuccess[None]:
        async with self._db.atomic():
            changed = await self._change(edition_id, before=before, after=after)

            if changed:
                await self._take_back_built(edition_id)

        return None if changed else await self._refusal(edition_id)

    async def _change(
        self, edition_id: str, *, before: Sequence[str], after: str
    ) -> bool:
        changed = await self._db.execute(
            "UPDATE editions SET state = ? WHERE id = ? "  # nosec B608
            f"AND state IN ({_common.placeholders(len(before))})",
            (after, edition_id, *before),
        )

        return changed == 1

    async def _take_back_built(self, edition_id: str) -> None:
        """A claim gives back the attempt it counted: the withdrawal is not the fault
        of the delivery."""

        await self._db.execute(
            "UPDATE deliveries SET state = 'queued', edition_id = NULL, "
            "placements_json = NULL, subject = NULL, link_kid = NULL, "
            "link_expires_at = NULL, render_version = NULL, "
            "attempts = CASE WHEN claimed_by IS NULL THEN attempts "
            "ELSE attempts - 1 END, "
            "claimed_by = NULL, available_at = app_now() "
            "WHERE state = 'built' AND edition_id = ?",
            (edition_id,),
        )

    async def _refusal(self, edition_id: str) -> EditionControlError:
        found = await self._db.fetch_one(
            "SELECT 1 AS found FROM editions WHERE id = ?", (edition_id,)
        )

        return (
            EditionControlError.NOT_FOUND
            if found is None
            else EditionControlError.WRONG_STATE
        )
