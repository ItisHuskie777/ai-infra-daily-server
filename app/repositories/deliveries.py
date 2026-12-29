from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from typing import override

from app.adapters.database import Given
from app.adapters.database import ImplementsDatabase
from app.adapters.database import Params
from app.adapters.database import Row
from app.models import Model
from app.models import ReaderLanguage
from app.repositories import _common
from app.result import ServiceError
from app.timestamps import from_iso
from app.timestamps import to_iso

_OPEN = "state IN ('queued', 'claimed', 'built')"
# So many workers can one digest cost that kills whoever works on it. An outage of the
# database or a rollout takes one or two claims, and leaves the digest alive.
MAX_LOST_CLAIMS = 4
# From so many lost claims on a digest is claimed alone. The first is mostly the fault
# of an outage, which takes one from every digest that was being worked on. Requests
# with one message each would then hold up everybody and exceed the provider's limit.
_ALONE_FROM = 2
# In the order in which the readers expected them. What was put off for a while keeps
# its place.
_IN_TURN = "due_at, id"
# The error of a digest that ended by it.
LOST_CLAIMS = "lost_claims"
_LOST_ONE = "CASE WHEN claimed_by IS NULL THEN 0 ELSE 1 END"
_IS_SUSPECT = f"lost_claims + {_LOST_ONE} >= {_ALONE_FROM}"
# A mail that has gone out, or may have.
_HANDED_OVER = "state IN ('sending', 'sent', 'unknown')"
_CLEARED_PINS = (
    "edition_id = NULL, placements_json = NULL, subject = NULL, link_kid = NULL, "
    "link_expires_at = NULL, render_version = NULL, language = NULL"
)
_CLAIM_COLUMNS = (
    "deliveries.id, deliveries.user_id, deliveries.local_date, deliveries.state, "
    "deliveries.claimed_by, deliveries.claim_epoch, deliveries.due_at, "
    "deliveries.expires_at, deliveries.edition_id, deliveries.placements_json, "
    "deliveries.subject, deliveries.link_kid, deliveries.link_expires_at, "
    "deliveries.render_version, deliveries.language"
)


def is_canary(alias: str) -> str:
    """The condition that a user is in the canary group: chosen by an operator, or by
    the last four characters of the id. The parameter is the bound of
    `app/reader_groups.py`."""

    return f"({alias}.canary = 1 OR substr({alias}.id, length({alias}.id) - 3) < ?)"


class DeliveryError(ServiceError):
    # Another worker has the claim, or the delivery has ended.
    LOST = "lost"

    @override
    def service(self) -> str:
        return "deliveries"


class Cohort(Model):
    timezone: str
    delivery_hour: int


class EnqueueSlot(Model):
    """The users of a cohort who get their digest at one minute."""

    cohort: Cohort
    local_date: str
    due_at: datetime
    expires_at: datetime
    # None takes the canary group, who all get it at once.
    jitter: int | None
    jitter_minutes: int
    canary_bound: str
    # No digest to a user who had one since then.
    gap_start: datetime
    gap_first_date: str


class DeliveryPins(Model):
    """Everything an email is rendered from. With the entries of the edition, which do
    not change, equal pins give equal bytes."""

    edition_id: str
    placements_json: str
    subject: str
    link_kid: str
    link_expires_at: datetime
    render_version: int
    language: ReaderLanguage = ReaderLanguage.EN


class ClaimedDelivery(Model):
    id: str
    user_id: str
    local_date: str
    claimed_by: str
    epoch: int
    due_at: datetime
    expires_at: datetime
    # There when an earlier claim built the digest and it was never accepted.
    pins: DeliveryPins | None


class EndedDelivery(Model):
    id: str
    state: str
    error: str


class BatchMember(Model):
    id: str
    user_id: str
    # None once the account is deleted.
    email: str | None
    local_date: str
    due_at: datetime
    expires_at: datetime
    pins: DeliveryPins


def _pins(row: Row) -> DeliveryPins | None:
    if row["edition_id"] is None:
        return None

    return DeliveryPins(
        edition_id=str(row["edition_id"]),
        placements_json=str(row["placements_json"]),
        subject=str(row["subject"]),
        link_kid=str(row["link_kid"]),
        link_expires_at=from_iso(row["link_expires_at"]),
        render_version=int(str(row["render_version"])),
        language=ReaderLanguage(str(row["language"] or ReaderLanguage.EN)),
    )


def _claimed(row: Row) -> ClaimedDelivery:
    return ClaimedDelivery(
        id=str(row["id"]),
        user_id=str(row["user_id"]),
        local_date=str(row["local_date"]),
        claimed_by=str(row["claimed_by"]),
        epoch=int(str(row["claim_epoch"])),
        due_at=from_iso(row["due_at"]),
        expires_at=from_iso(row["expires_at"]),
        pins=_pins(row),
    )


def _member(row: Row) -> BatchMember:
    pins = _pins(row)
    # A delivery gets its batch after its pins, and both go together.
    assert pins is not None

    return BatchMember(
        id=str(row["id"]),
        user_id=str(row["user_id"]),
        email=None if row["email"] is None else str(row["email"]),
        local_date=str(row["local_date"]),
        due_at=from_iso(row["due_at"]),
        expires_at=from_iso(row["expires_at"]),
        pins=pins,
    )


def _fences(
    deliveries: Sequence[ClaimedDelivery],
) -> Iterator[tuple[str, list[object]]]:
    """The condition that a row is one of `deliveries` under the claim that this worker
    made, in pieces of a few fixed sizes, and its parameters."""

    by_id = {delivery.id: delivery for delivery in deliveries}

    for ids in _common.id_lists(sorted(by_id)):
        values = ", ".join(["(?, ?, CAST(? AS INTEGER))"] * len(ids))
        params: list[object] = []

        for id in ids:
            params.extend((id, by_id[id].claimed_by, by_id[id].epoch))

        yield f"(id, claimed_by, claim_epoch) IN (VALUES {values})", params


class DeliveryRepository:
    """A worker changes a claimed delivery only while the claim is still its own: every
    change names the holder and the epoch, and one that comes too late changes no row.
    A method that takes a list returns the ids it did change."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def cohorts(self) -> list[Cohort]:
        rows = await self._db.fetch_all(
            "SELECT DISTINCT timezone, delivery_hour FROM users WHERE status = 'active'"
        )

        return [
            Cohort(
                timezone=str(row["timezone"]),
                delivery_hour=int(str(row["delivery_hour"])),
            )
            for row in rows
        ]

    async def enqueue(
        self, slot: EnqueueSlot, *, after_user: str, limit: int
    ) -> list[str]:
        """The users who got a delivery, from the first after `after_user` on. A user
        who has one for the date, has one open for another date or had one since
        `gap_start` gets none. Two workers may do this at once.

        NOTE: The conflict names no index. With one named, PostgreSQL reports a
        duplicate in the primary key as an error when two workers insert together."""

        group = (
            is_canary("u")
            if slot.jitter is None
            else f"NOT {is_canary('u')} AND u.jitter_slot % ? = ?"
        )

        jitter = () if slot.jitter is None else (slot.jitter_minutes, slot.jitter)

        rows = await self._db.execute_returning(
            "INSERT INTO deliveries (id, user_id, local_date, state, available_at, "  # nosec B608
            "due_at, expires_at, created_at) "
            "SELECT u.id || ':' || ?, u.id, ?, 'queued', ?, ?, ?, app_now() "
            "FROM users u WHERE u.status = 'active' AND u.timezone = ? "
            f"AND u.delivery_hour = ? AND u.id > ? AND {group} "
            "AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.user_id = u.id "
            "AND d.local_date = ?) "
            "AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.user_id = u.id "
            "AND d.local_date >= ? AND (d.state IN ('queued', 'claimed', 'built', "
            "'sending') OR (d.state IN ('sent', 'unknown') AND d.finished_at > ?))) "
            "ORDER BY u.id LIMIT ? ON CONFLICT DO NOTHING RETURNING user_id",
            (
                slot.local_date,
                slot.local_date,
                to_iso(slot.due_at),
                to_iso(slot.due_at),
                to_iso(slot.expires_at),
                slot.cohort.timezone,
                slot.cohort.delivery_hour,
                after_user,
                slot.canary_bound,
                *jitter,
                slot.local_date,
                slot.gap_first_date,
                to_iso(slot.gap_start),
                limit,
            ),
        )

        return [str(row["user_id"]) for row in rows]

    async def claim(
        self,
        worker: str,
        *,
        limit: int,
        seconds: float,
        max_attempts: int,
        regular_due_by: datetime | None,
        canary_due_by: datetime | None,
        canary_bound: str,
    ) -> list[ClaimedDelivery]:
        """Takes what is due by the moment given for each group; None takes nothing of
        that group. What an earlier claim built stays built.

        A claim counts as an attempt until it is given back. One that ran out counts no
        second time, but as a lost claim: its worker died or lost the database, and the
        delivery may be the reason. After the second one it is claimed alone, before the
        others. So a digest that kills its worker costs those claimed with it two claims
        at most, and the last ones before `MAX_LOST_CLAIMS` are its own."""

        group, params = _due(regular_due_by, canary_due_by, canary_bound)

        # NOTE: The first condition follows from the second. It is what tells the
        # planner that the small index `deliveries_suspect` has all of them.
        alone = await self._claim(
            f"lost_claims >= 1 AND {_IS_SUSPECT} "
            "AND (claimed_by IS NOT NULL AND lost_claims < ? "
            f"OR claimed_by IS NULL AND attempts < ?) AND {group}",
            (
                MAX_LOST_CLAIMS - 1,
                max_attempts,
                *params,
                1,
                worker,
                seconds,
            ),
        )

        if len(alone) > 0:
            return alone

        return await self._claim(
            f"NOT ({_IS_SUSPECT}) "
            f"AND (claimed_by IS NOT NULL OR attempts < ?) AND {group}",
            (max_attempts, *params, limit, worker, seconds),
        )

    async def _claim(self, condition: str, params: Params) -> list[ClaimedDelivery]:
        rows = await self._db.execute_returning(
            self._db.dialect.claim(
                table="deliveries",
                where=f"{_OPEN} AND available_at <= app_now() "
                f"AND expires_at > app_now() AND {condition}",
                order_by=_IN_TURN,
                assignments="state = CASE WHEN edition_id IS NULL THEN 'claimed' "
                "ELSE 'built' END, claimed_by = ?, claim_epoch = claim_epoch + 1, "
                "attempts = attempts + CASE WHEN claimed_by IS NULL THEN 1 ELSE 0 END, "
                f"lost_claims = lost_claims + {_LOST_ONE}, "
                "available_at = app_now_plus(?), error = NULL",
                returning=_CLAIM_COLUMNS,
            ),
            params,
        )

        return sorted((_claimed(row) for row in rows), key=lambda found: found.id)

    async def mark_deferred(
        self,
        *,
        limit: int,
        regular_due_by: datetime | None,
        canary_due_by: datetime | None,
        canary_bound: str,
    ) -> int:
        """Notes on each delivery that waits for a fresh edition why it does, once. The
        count is of the ones this call noted, so the workers together count each one a
        single time."""

        group, params = _due(regular_due_by, canary_due_by, canary_bound)

        rows = await self._db.execute_returning(
            self._db.dialect.claim(
                table="deliveries",
                where="state = 'queued' AND available_at <= app_now() "
                f"AND error IS NULL AND NOT {group}",
                order_by=_IN_TURN,
                assignments="error = 'stale_edition'",
                returning="deliveries.id",
            ),
            (*params, limit),
        )

        return len(rows)

    async def mark_capped(self, *, limit: int) -> int:
        """Notes on each delivery that is due and waits for the next day of the cap why
        it does. The count is that of `mark_deferred`."""

        rows = await self._db.execute_returning(
            self._db.dialect.claim(
                table="deliveries",
                where="state IN ('queued', 'built') AND claimed_by IS NULL "
                "AND available_at <= app_now() AND expires_at > app_now() "
                "AND error IS NULL",
                order_by=_IN_TURN,
                assignments="error = 'daily_cap'",
                returning="deliveries.id",
            ),
            (limit,),
        )

        return len(rows)

    async def store_builds(
        self,
        builds: Sequence[tuple[ClaimedDelivery, DeliveryPins]],
        *,
        seconds: float,
    ) -> list[str]:
        """Stores what was chosen for all of them, and renews their claims."""

        if len(builds) == 0:
            return []

        given = self._db.dialect.given(
            {
                "id": "text",
                "holder": "text",
                "epoch": "integer",
                "edition_id": "text",
                "placements_json": "text",
                "subject": "text",
                "link_kid": "text",
                "link_expires_at": "text",
                "render_version": "integer",
                "language": "text",
            },
            [
                (
                    delivery.id,
                    delivery.claimed_by,
                    delivery.epoch,
                    pins.edition_id,
                    pins.placements_json,
                    pins.subject,
                    pins.link_kid,
                    to_iso(pins.link_expires_at),
                    pins.render_version,
                    pins.language.value,
                )
                for delivery, pins in builds
            ],
        )

        return await self._change_given(
            given,
            fence="deliveries.claimed_by = given.holder "
            "AND deliveries.claim_epoch = given.epoch "
            f"AND deliveries.{_common.state_in('claimed', 'built')}",
            assignments="state = 'built', edition_id = given.edition_id, "
            "placements_json = given.placements_json, subject = given.subject, "
            "link_kid = given.link_kid, link_expires_at = given.link_expires_at, "
            "render_version = given.render_version, language = given.language, "
            "available_at = app_now_plus(?)",
            params=(seconds,),
        )

    async def end(
        self, deliveries: Sequence[ClaimedDelivery], *, state: str, error: str | None
    ) -> list[str]:
        """Ends claimed deliveries that are never sent: skipped, cancelled or
        failed."""

        return await self._change_claimed(
            deliveries,
            "state = ?, error = ?, claimed_by = NULL, finished_at = app_now()",
            (state, error),
        )

    async def release(
        self,
        deliveries: Sequence[ClaimedDelivery],
        *,
        delay_seconds: float,
        error: str | None = None,
        is_own_fault: bool = False,
    ) -> list[str]:
        """Gives claims back. The attempt is taken off the count again unless the
        delivery itself failed."""

        return await self._change_claimed(
            deliveries,
            "state = CASE WHEN edition_id IS NULL THEN 'queued' ELSE 'built' END, "
            "attempts = attempts - ?, claimed_by = NULL, "
            "available_at = app_now_plus(?), error = ?",
            (0 if is_own_fault else 1, delay_seconds, error),
        )

    async def requeue(self, deliveries: Sequence[ClaimedDelivery]) -> list[str]:
        """Gives claims back to be built again, from an edition chosen then."""

        return await self._change_claimed(
            deliveries,
            f"state = 'queued', {_CLEARED_PINS}, attempts = attempts - 1, "
            "claimed_by = NULL, available_at = app_now()",
            (),
        )

    async def take_back_built(self, edition_ids: Sequence[str]) -> None:
        """Digests of editions that were changed are built again. A claim gives back
        the attempt it counted: the change is not the fault of the delivery.

        NOTE: Unlike a change by a key, this one needs the index of open rows, since
        no index has the edition. So its condition on `state` is written plainly."""

        await self._db.execute_returning(
            self._db.dialect.change_in_order(
                table="deliveries",
                where="state = 'built' AND edition_id "
                f"IN ({_common.placeholders(len(edition_ids))})",
                assignments=f"state = 'queued', {_CLEARED_PINS}, "
                "attempts = CASE WHEN claimed_by IS NULL THEN attempts "
                "ELSE attempts - 1 END, "
                "claimed_by = NULL, available_at = app_now()",
            ),
            tuple(edition_ids),
        )

    async def requeue_failed(self, local_date: str) -> int:
        """Queues the digests of a day again that ended as failed, those still in time.
        None of them was accepted: one that may have been ends as unknown. A reader who
        has left since is found when the digest is put into a batch."""

        queued = await self._db.execute_returning(
            self._db.dialect.change_in_order(
                table="deliveries",
                where="local_date = ? AND state = 'failed' AND expires_at > app_now()",
                assignments=f"state = 'queued', {_CLEARED_PINS}, attempts = 0, "
                "lost_claims = 0, batch_id = NULL, claimed_by = NULL, error = NULL, "
                "finished_at = NULL, available_at = app_now()",
            ),
            (local_date,),
        )

        return len(queued)

    async def cancel_open(self, user_id: str) -> int:
        """A digest that is already with the provider cannot be called back."""

        cancelled = await self._db.execute_returning(
            self._db.dialect.change_in_order(
                table="deliveries",
                where="user_id = ? "
                f"AND {_common.state_in('queued', 'claimed', 'built')}",
                assignments="state = 'cancelled', finished_at = app_now()",
            ),
            (user_id,),
        )

        return len(cancelled)

    async def put_in_batch(
        self, deliveries: Sequence[ClaimedDelivery], batch_id: str
    ) -> list[str]:
        """From here on the batch holds the claim."""

        return await self._change_claimed(
            deliveries,
            "state = 'sending', batch_id = ?, claimed_by = NULL",
            (batch_id,),
            before=("built",),
        )

    async def users_with_recent_digest(
        self,
        user_ids: Sequence[str],
        *,
        since: datetime,
        first_date: str,
        except_batch: str = "",
    ) -> set[str]:
        """Users with a digest that went out, or may have, since the moment.
        `except_batch` is the batch their next digest is in."""

        found: set[str] = set()

        for ids in _common.id_lists(user_ids):
            rows = await self._db.fetch_all(
                "SELECT DISTINCT user_id FROM deliveries "  # nosec B608
                f"WHERE user_id IN ({_common.placeholders(len(ids))}) "
                "AND local_date >= ? AND ("
                "(state = 'sending' AND batch_id <> ?) "
                "OR (state IN ('sent', 'unknown') AND finished_at > ?))",
                (*ids, first_date, except_batch, to_iso(since)),
            )

            found.update(str(row["user_id"]) for row in rows)

        return found

    async def received(
        self, user_ids: Sequence[str], *, first_date: str
    ) -> list[tuple[str, str]]:
        """User id and placements of every digest that went out, or may have."""

        found: list[tuple[str, str]] = []

        for ids in _common.id_lists(user_ids):
            rows = await self._db.fetch_all(
                "SELECT user_id, placements_json FROM deliveries "  # nosec B608
                f"WHERE user_id IN ({_common.placeholders(len(ids))}) "
                f"AND local_date >= ? AND {_HANDED_OVER} "
                "AND placements_json IS NOT NULL",
                (*ids, first_date),
            )

            found.extend(
                (str(row["user_id"]), str(row["placements_json"])) for row in rows
            )

        return found

    async def end_overdue(
        self, *, max_attempts: int, limit: int
    ) -> list[EndedDelivery]:
        """Ends open deliveries whose time is over, whoever holds them, those that
        failed too often themselves, and those whose last claim ran out."""

        rows = await self._db.execute_returning(
            self._db.dialect.claim(
                table="deliveries",
                where=f"{_OPEN} AND (expires_at <= app_now() "
                "OR (attempts >= ? AND claimed_by IS NULL) "
                "OR (lost_claims >= ? AND claimed_by IS NOT NULL "
                "AND available_at <= app_now()))",
                order_by=_IN_TURN,
                assignments="error = CASE WHEN expires_at <= app_now() "
                "THEN COALESCE(error, 'too_late') "
                "WHEN claimed_by IS NULL THEN 'too_many_attempts' "
                f"ELSE '{LOST_CLAIMS}' END, "
                f"lost_claims = lost_claims + CASE WHEN available_at <= app_now() "
                f"THEN {_LOST_ONE} ELSE 0 END, "
                "state = CASE WHEN expires_at <= app_now() THEN 'expired' "
                "ELSE 'failed' END, claimed_by = NULL, finished_at = app_now()",
                returning="deliveries.id, deliveries.state, deliveries.error",
            ),
            (max_attempts, MAX_LOST_CLAIMS - 1, limit),
        )

        return [EndedDelivery.model_validate(dict(row)) for row in rows]

    # The deliveries of a batch. The caller has locked the batch in the same block and
    # found that it holds it, which is the fence for these.

    async def members(self, batch_id: str) -> list[BatchMember]:
        """In the order of their messages."""

        rows = await self._db.fetch_all(
            "SELECT d.id, d.user_id, u.email, d.local_date, d.due_at, d.expires_at, "
            "d.edition_id, d.placements_json, d.subject, d.link_kid, "
            "d.link_expires_at, d.render_version, d.language "
            "FROM deliveries d JOIN users u ON u.id = d.user_id "
            "WHERE d.batch_id = ? AND d.state = 'sending' ORDER BY d.id",
            (batch_id,),
        )

        return [_member(row) for row in rows]

    async def mark_sent(
        self, batch_id: str, message_ids: Mapping[str, str | None]
    ) -> None:
        if len(message_ids) == 0:
            return

        given = self._db.dialect.given(
            {"id": "text", "message_id": "text"}, list(message_ids.items())
        )

        await self._change_given(
            given,
            fence="deliveries.batch_id = ? "
            f"AND deliveries.{_common.state_in('sending')}",
            fence_params=(batch_id,),
            assignments="state = 'sent', provider_message_id = given.message_id, "
            "finished_at = app_now()",
        )

    async def end_batch(self, batch_id: str, *, state: str, error: str | None) -> int:
        """Ends what is still being sent in the batch. Returns how many."""

        return await self._db.execute(
            "UPDATE deliveries SET state = ?, error = ?, finished_at = app_now() "
            "WHERE batch_id = ? AND state = 'sending'",
            (state, error, batch_id),
        )

    async def leave_batch(
        self,
        batch_id: str,
        *,
        delay_seconds: float,
        keep_pins: bool,
        error: str | None = None,
    ) -> int:
        """Back to built, or to queued without the pins. Nothing of the batch was
        accepted for a reason that is not the delivery's, so the attempt is taken off
        the count again."""

        pins = "" if keep_pins else f"{_CLEARED_PINS}, "

        return await self._db.execute(
            f"UPDATE deliveries SET {pins}state = ?, batch_id = NULL, "  # nosec B608
            "attempts = attempts - 1, available_at = app_now_plus(?), error = ? "
            "WHERE batch_id = ? AND state = 'sending'",
            ("built" if keep_pins else "queued", delay_seconds, error, batch_id),
        )

    async def move_to_batch(
        self, ids: Sequence[str], *, source: str, target: str
    ) -> None:
        for chunk in _common.id_lists(ids):
            await self._db.execute(
                "UPDATE deliveries SET batch_id = ? "  # nosec B608
                "WHERE batch_id = ? AND state = 'sending' "
                f"AND id IN ({_common.placeholders(len(chunk))})",
                (target, source, *chunk),
            )

    async def cancel_in_batch(
        self, batch_id: str, ids: Sequence[str], *, error: str
    ) -> None:
        for chunk in _common.id_lists(ids):
            await self._db.execute(
                "UPDATE deliveries SET state = 'cancelled', error = ?, "  # nosec B608
                "finished_at = app_now() WHERE batch_id = ? AND state = 'sending' "
                f"AND id IN ({_common.placeholders(len(chunk))})",
                (error, batch_id, *chunk),
            )

    async def _change_given(
        self,
        given: Given,
        *,
        fence: str,
        assignments: str,
        fence_params: Params = (),
        params: Params = (),
    ) -> list[str]:
        """Changes many rows, each to values of its own, in one statement. They are
        locked in the order of their ids, as in `change_in_order`."""

        rows = await self._db.execute_returning(
            f"WITH given AS MATERIALIZED ({given.source}), "  # nosec B608
            "chosen AS MATERIALIZED (SELECT deliveries.id AS chosen_id "
            "FROM deliveries JOIN given ON given.id = deliveries.id "
            f"WHERE {fence} ORDER BY deliveries.id {self._db.dialect.for_update}) "
            f"UPDATE deliveries SET {assignments} FROM chosen "
            "JOIN given ON given.id = chosen.chosen_id "
            "WHERE deliveries.id = chosen.chosen_id RETURNING deliveries.id",
            (*given.params, *fence_params, *params),
        )

        return [str(row["id"]) for row in rows]

    async def _change_claimed(
        self,
        deliveries: Sequence[ClaimedDelivery],
        assignments: str,
        params: Params,
        *,
        before: Sequence[str] = ("claimed", "built"),
    ) -> list[str]:
        changed: list[str] = []

        for fence, fence_params in _fences(deliveries):
            rows = await self._db.execute_returning(
                self._db.dialect.change_in_order(
                    table="deliveries",
                    where=f"{_common.state_in(*before)} AND {fence}",
                    assignments=assignments,
                ),
                (*fence_params, *params),
            )

            changed.extend(str(row["id"]) for row in rows)

        return changed


def _due(
    regular: datetime | None, canary: datetime | None, bound: str
) -> tuple[str, tuple[str, ...]]:
    """The condition that a delivery is due by the moment of its group. No time is
    before the empty text, which stands for "never"."""

    regular_text = "" if regular is None else to_iso(regular)
    canary_text = "" if canary is None else to_iso(canary)

    if regular_text == canary_text:
        return "(due_at <= ?)", (regular_text,)

    member = (
        "EXISTS (SELECT 1 FROM users u WHERE u.id = deliveries.user_id "  # nosec B608
        f"AND {is_canary('u')})"
    )

    return (
        f"((due_at <= ? AND NOT {member}) OR (due_at <= ? AND {member}))",
        (regular_text, bound, canary_text, bound),
    )
