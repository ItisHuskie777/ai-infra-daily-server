import asyncio
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta

from app import keys
from app import logging
from app import metrics
from app import settings
from app.adapters.email import EmailMessage
from app.delivery import build
from app.delivery import payload
from app.delivery._common import DeliveryContext
from app.delivery.build import RenderedDigest
from app.delivery.editions import Editions
from app.delivery.editions import PreparedEdition
from app.repositories.deliveries import BatchMember
from app.repositories.deliveries import ClaimedDelivery
from app.repositories.send_batches import SendBatch
from app.result import is_error

logger = logging.get_logger(__name__)

_BUSY_SECONDS = 5.0
_HOLD_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class BuiltDigest:
    delivery: ClaimedDelivery
    edition_id: str
    event_ids: frozenset[str]
    digest: RenderedDigest


@dataclass(frozen=True, slots=True)
class Addressed:
    message: EmailMessage
    delivery_id: str
    due_at: datetime


@dataclass(frozen=True, slots=True)
class OpenBatch:
    """Stored and held by this worker, so the provider may be asked."""

    batch: SendBatch
    addressed: tuple[Addressed, ...]
    # The provider may have accepted it on an earlier attempt.
    is_repeat: bool
    # A reader of the first attempt has left since and is no longer in it.
    is_reduced: bool = False
    # Why nothing is left to send, when nothing is.
    problem: str = "gone"

    @property
    def messages(self) -> tuple[EmailMessage, ...]:
        return tuple(entry.message for entry in self.addressed)


@dataclass(frozen=True, slots=True)
class _Verdict:
    accepted: frozenset[str]
    # User id to the reason.
    refused: Mapping[str, str]


def address_macs(ctx: DeliveryContext, address: str) -> tuple[str, ...]:
    """The hashes under which an address can be suppressed. The first is for writing."""

    normalised = keys.normalise_email(address)

    return keys.macs(
        ctx.keyrings.email, address if is_error(normalised) else normalised
    )


def start_of_day(now: datetime) -> datetime:
    """The daily cap counts in UTC days."""

    return now.replace(hour=0, minute=0, second=0, microsecond=0)


async def _judge(
    ctx: DeliveryContext,
    addresses: Mapping[str, str],
    *,
    now: datetime,
    batch_id: str = "",
) -> _Verdict:
    """MUST run in the transaction that uses the verdict. A user in neither part is
    being changed by somebody else right now, or has another address by now."""

    locked = await ctx.recipients.lock(list(addresses))
    macs = {id: address_macs(ctx, addresses[id]) for id in locked}

    suppressed = await ctx.recipients.suppressed(
        [value for values in macs.values() for value in values]
    )

    since = now - timedelta(hours=settings.MIN_DELIVERY_GAP_HOURS)

    recent = await ctx.deliveries.users_with_recent_digest(
        list(locked),
        since=since,
        first_date=(since - timedelta(days=2)).date().isoformat(),
        except_batch=batch_id,
    )

    refused: dict[str, str] = {}

    for id, user in locked.items():
        if not user.is_active or user.email is None:
            refused[id] = "not_active"
        elif not suppressed.isdisjoint(macs[id]):
            refused[id] = "suppressed"
        elif id in recent:
            refused[id] = "too_soon"

    return _Verdict(
        accepted=frozenset(
            id
            for id, user in locked.items()
            if id not in refused and user.email == addresses[id]
        ),
        refused=refused,
    )


async def _room(ctx: DeliveryContext, *, now: datetime) -> int | None:
    """How many messages the daily cap still allows; None without a cap."""

    if settings.DELIVERY_DAILY_CAP == 0:
        return None

    used = await ctx.batches.messages_since(start_of_day(now))

    return max(0, settings.DELIVERY_DAILY_CAP - used)


async def is_cap_reached(ctx: DeliveryContext, *, now: datetime) -> bool:
    return await _room(ctx, now=now) == 0


async def _store(
    ctx: DeliveryContext,
    batch_id: str,
    built: Sequence[BuiltDigest],
    *,
    now: datetime,
) -> tuple[OpenBatch | None, int]:
    """Also the number of digests cancelled."""

    edition_id = built[0].edition_id

    async with ctx.database.atomic():
        # NOTE: The lock on the edition is held until the end. A hold, a revocation or
        # an unpublished event therefore comes before this batch or after it, and the
        # count of the daily cap includes every earlier batch of the edition.
        if not await ctx.editions.lock_published(edition_id):
            await ctx.deliveries.requeue([digest.delivery for digest in built])

            return None, 0

        unpublished = await ctx.editions.unpublished_events(edition_id)

        await ctx.deliveries.requeue(
            [
                digest.delivery
                for digest in built
                if not digest.event_ids.isdisjoint(unpublished)
            ]
        )

        current = {
            digest.delivery.user_id: digest
            for digest in built
            if digest.event_ids.isdisjoint(unpublished)
        }

        verdict = await _judge(
            ctx,
            {id: digest.digest.message.to for id, digest in current.items()},
            now=now,
        )

        cancelled = 0

        for reason in sorted(set(verdict.refused.values())):
            ended = await ctx.deliveries.end(
                [
                    current[id].delivery
                    for id, given in verdict.refused.items()
                    if given == reason
                ],
                state="cancelled",
                error=reason,
            )

            cancelled += len(ended)

        room = await _room(ctx, now=now)
        wanted = [current[id].delivery for id in sorted(verdict.accepted)][:room]
        taken = set(await ctx.deliveries.put_in_batch(wanted, batch_id))

        chosen = sorted(
            (digest for digest in built if digest.delivery.id in taken),
            key=lambda digest: digest.delivery.id,
        )

        if len(chosen) == 0:
            return None, cancelled

        batch = await ctx.batches.create_sending(
            batch_id,
            worker=ctx.worker,
            seconds=ctx.timings.batch,
            payload_sha256=build.batch_sha256([digest.digest for digest in chosen]),
        )

    return (
        OpenBatch(
            batch=batch,
            addressed=tuple(
                Addressed(
                    message=digest.digest.message,
                    delivery_id=digest.delivery.id,
                    due_at=digest.delivery.due_at,
                )
                for digest in chosen
            ),
            is_repeat=False,
        ),
        cancelled,
    )


async def open_batch(
    ctx: DeliveryContext, built: Sequence[BuiltDigest], *, now: datetime
) -> OpenBatch | None:
    """Puts digests of one edition into a new batch. Those that may not be sent any
    more are cancelled or queued again; the rest of them is given back.

    When the connection breaks at the commit, this raises and nobody knows whether the
    batch is stored. Nothing is sent then. If it is stored, it is claimed like the batch
    of a worker that died, and sent under its key; if not, the claims run out."""

    opened, cancelled = await _store(ctx, ctx.ids.new(), built, now=now)
    metrics.DELIVERIES.increment(cancelled, state="cancelled")

    # This changes only what the batch left behind in the hands of this worker.
    await ctx.deliveries.release(
        [digest.delivery for digest in built], delay_seconds=_BUSY_SECONDS
    )

    return opened


def _render_members(
    ctx: DeliveryContext, members: Sequence[BatchMember], edition: PreparedEdition
) -> dict[str, RenderedDigest]:
    """By delivery id. A member whose address is gone has no message."""

    ring = ctx.keyrings.link

    return {
        member.id: build.render_digest(
            member.pins,
            edition,
            delivery_id=member.id,
            user_id=member.user_id,
            local_date=member.local_date,
            email=member.email,
            key=keys.find(ring, member.pins.link_kid) or ring[0],
        )
        for member in members
        if member.email is not None
    }


def _addressed(
    members: Sequence[BatchMember], digests: Mapping[str, RenderedDigest]
) -> tuple[Addressed, ...]:
    return tuple(
        Addressed(
            message=digests[member.id].message,
            delivery_id=member.id,
            due_at=member.due_at,
        )
        for member in members
        if member.id in digests
    )


@dataclass(frozen=True, slots=True)
class _Standing:
    """What is true of a stored batch while its rows are locked."""

    is_published: bool
    # The edition or a story in the batch was taken back.
    is_withdrawn: bool
    verdict: _Verdict


async def _lock_and_judge(
    ctx: DeliveryContext,
    batch: SendBatch,
    members: Sequence[BatchMember],
    *,
    now: datetime,
) -> _Standing | None:
    """Within the transaction of the caller. The order of the locks is that of every
    other step: edition, readers, batch. None when the batch is no longer held."""

    edition_id = members[0].pins.edition_id
    is_published = await ctx.editions.lock_published(edition_id)
    unpublished = await ctx.editions.unpublished_events(edition_id)

    verdict = await _judge(
        ctx,
        {member.user_id: member.email for member in members if member.email},
        now=now,
        batch_id=batch.id,
    )

    if not await ctx.batches.lock(batch):
        return None

    return _Standing(
        is_published=is_published,
        is_withdrawn=not is_published or _holds_any(members, unpublished),
        verdict=verdict,
    )


async def _still_wanted(
    ctx: DeliveryContext,
    batch: SendBatch,
    members: Sequence[BatchMember],
    *,
    now: datetime,
) -> list[BatchMember] | None:
    """The members of a batch that may have been accepted who would still get it: none
    when its edition was revoked or a story in it withdrawn. None when the batch has to
    wait, or is no longer held. An operator's change comes before this or sees that the
    request was made."""

    if len(members) == 0:
        return []

    async with ctx.database.atomic():
        standing = await _lock_and_judge(ctx, batch, members, now=now)

        if standing is None:
            return None

        if not standing.is_published and await ctx.batches.waits_for_a_hold(batch):
            await ctx.batches.release(batch, delay_seconds=_HOLD_SECONDS)

            return None

        if standing.is_withdrawn:
            return []

        verdict = standing.verdict

        if _is_any_busy(members, verdict):
            await ctx.batches.release(batch, delay_seconds=_BUSY_SECONDS)

            return None

    # Another digest since then would be the fault of this service, not their wish.
    return [
        member
        for member in members
        if member.user_id in verdict.accepted
        or verdict.refused.get(member.user_id) == "too_soon"
    ]


def _holds_any(members: Sequence[BatchMember], unpublished: frozenset[str]) -> bool:
    return any(
        event_id in unpublished
        for member in members
        for event_id, _ in build.placed_events(member.pins.placements_json)
    )


def _is_any_busy(members: Sequence[BatchMember], verdict: _Verdict) -> bool:
    known = verdict.accepted | verdict.refused.keys()

    return any(member.user_id not in known for member in members if member.email)


async def _start_pending(
    ctx: DeliveryContext,
    batch: SendBatch,
    members: Sequence[BatchMember],
    digests: Mapping[str, RenderedDigest],
    *,
    now: datetime,
) -> OpenBatch | None:
    """The first attempt of half a batch. Nothing in it was ever accepted, so readers
    and edition are looked at again as for a new batch."""

    async with ctx.database.atomic():
        standing = await _lock_and_judge(ctx, batch, members, now=now)

        if standing is None:
            return None

        if standing.is_withdrawn:
            await ctx.deliveries.leave_batch(batch.id, delay_seconds=0, keep_pins=False)
            await ctx.batches.finish(batch, state="dissolved", error="edition")

            return None

        verdict = standing.verdict

        if _is_any_busy(members, verdict):
            await ctx.batches.release(batch, delay_seconds=_BUSY_SECONDS)

            return None

        chosen = [member for member in members if member.user_id in verdict.accepted]

        # An account without an address is deleted.
        reasons = {
            member.id: verdict.refused.get(member.user_id, "not_active")
            for member in members
            if member.user_id not in verdict.accepted
        }

        for reason in sorted(set(reasons.values())):
            await ctx.deliveries.cancel_in_batch(
                batch.id,
                [id for id, given in reasons.items() if given == reason],
                error=reason,
            )

        if len(chosen) == 0:
            await ctx.batches.finish(batch, state="dissolved", error="empty")

            return None

        sha256 = build.batch_sha256([digests[member.id] for member in chosen])
        await ctx.batches.start(batch, payload_sha256=sha256)

    return OpenBatch(
        batch=batch.model_copy(update={"state": "sending", "payload_sha256": sha256}),
        addressed=_addressed(chosen, digests),
        is_repeat=False,
    )


async def _repeat(
    ctx: DeliveryContext, batch: SendBatch, editions: Editions, *, now: datetime
) -> OpenBatch | None:
    """A batch that may have been accepted, as it was, whatever is deployed since, but
    without the readers who have left. The key keeps that safe: if the first attempt
    was accepted, the provider answers other bytes with a conflict and sends nothing;
    if it was not, these messages are the first."""

    members = await ctx.deliveries.members(batch.id)
    wanted = await _still_wanted(ctx, batch, members, now=now)

    if wanted is None:
        return None

    if len(wanted) == 0:
        return OpenBatch(
            batch=batch, addressed=(), is_repeat=True, problem="withdrawn_or_left"
        )

    if batch.payload is not None:
        by_address = {member.email: member for member in wanted}
        messages = await asyncio.to_thread(payload.unpack, batch.payload)

        return OpenBatch(
            batch=batch,
            addressed=tuple(
                Addressed(message=message, delivery_id=member.id, due_at=member.due_at)
                for message in messages
                for member in (by_address.get(message.to),)
                if member is not None
            ),
            is_repeat=True,
            is_reduced=any(message.to not in by_address for message in messages),
        )

    edition = await editions.get(wanted[0].pins.edition_id)

    if edition is None:
        return OpenBatch(batch=batch, addressed=(), is_repeat=True)

    digests = await asyncio.to_thread(_render_members, ctx, wanted, edition)
    is_reduced = len(wanted) < len(members)
    sha256 = build.batch_sha256([digests[member.id] for member in wanted])

    if sha256 != batch.payload_sha256 and not is_reduced:
        logger.warning(
            "A batch is not rendered as it was the first time.",
            extra={"batch_id": batch.id, "attempts": batch.attempts},
        )

    return OpenBatch(
        batch=batch,
        addressed=_addressed(wanted, digests),
        is_repeat=True,
        is_reduced=is_reduced,
    )


async def reopen(
    ctx: DeliveryContext, batch: SendBatch, editions: Editions, *, now: datetime
) -> OpenBatch | None:
    """A claimed batch, ready to be asked for."""

    if batch.state == "sending":
        return await _repeat(ctx, batch, editions, now=now)

    members = await ctx.deliveries.members(batch.id)

    edition = (
        await editions.get(members[0].pins.edition_id) if len(members) > 0 else None
    )

    if edition is None:
        return OpenBatch(batch=batch, addressed=(), is_repeat=False)

    digests = await asyncio.to_thread(_render_members, ctx, members, edition)

    return await _start_pending(ctx, batch, members, digests, now=now)
