# NOTE: How a batch comes to be and how it begins again. Whatever is decided here about
# a reader (is the account active, is the address suppressed, has a digest gone out just
# now) is decided in the transaction that puts the digest into the batch.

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


@dataclass(frozen=True, slots=True)
class BuiltDigest:
    delivery: ClaimedDelivery
    edition_id: str
    event_ids: frozenset[str]
    digest: RenderedDigest


@dataclass(frozen=True, slots=True)
class Addressed:
    """A message and the delivery it is for: None when the account has gone since."""

    message: EmailMessage
    delivery_id: str | None
    due_at: datetime | None


@dataclass(frozen=True, slots=True)
class OpenBatch:
    """Stored and held by this worker, so the provider may be asked."""

    batch: SendBatch
    addressed: tuple[Addressed, ...]
    # The provider may have accepted it on an earlier attempt.
    is_repeat: bool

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


def _addressed_as_stored(
    stored: bytes, members: Sequence[BatchMember]
) -> tuple[Addressed, ...]:
    """An address belongs to one user, so it says whose message it is."""

    by_address = {member.email: member for member in members}

    return tuple(
        Addressed(
            message=message,
            delivery_id=None if member is None else member.id,
            due_at=None if member is None else member.due_at,
        )
        for message in payload.unpack(stored)
        for member in (by_address.get(message.to),)
    )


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
        edition_id = members[0].pins.edition_id
        is_published = await ctx.editions.lock_published(edition_id)
        unpublished = await ctx.editions.unpublished_events(edition_id)

        verdict = await _judge(
            ctx,
            {
                member.user_id: member.email
                for member in members
                if member.email is not None
            },
            now=now,
            batch_id=batch.id,
        )

        if not await ctx.batches.lock(batch):
            return None

        is_withdrawn = not is_published or any(
            event_id in unpublished
            for member in members
            for event_id, _ in build.placed_events(member.pins.placements_json)
        )

        if is_withdrawn:
            await ctx.deliveries.leave_batch(batch.id, delay_seconds=0, keep_pins=False)
            await ctx.batches.finish(batch, state="dissolved", error="edition")

            return None

        known = verdict.accepted | verdict.refused.keys()

        if any(member.user_id not in known for member in members if member.email):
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


async def reopen(
    ctx: DeliveryContext, batch: SendBatch, editions: Editions, *, now: datetime
) -> OpenBatch | None:
    """A claimed batch, ready to be asked for. One that may have been accepted is
    repeated as it was, whatever has happened to its readers or its edition: under the
    same key the provider answers what it answered then."""

    members = await ctx.deliveries.members(batch.id)

    if batch.payload is not None:
        return OpenBatch(
            batch=batch,
            addressed=_addressed_as_stored(batch.payload, members),
            is_repeat=True,
        )

    edition = (
        await editions.get(members[0].pins.edition_id) if len(members) > 0 else None
    )

    if edition is None:
        return OpenBatch(batch=batch, addressed=(), is_repeat=batch.state == "sending")

    digests = await asyncio.to_thread(_render_members, ctx, members, edition)

    if batch.state == "pending":
        return await _start_pending(ctx, batch, members, digests, now=now)

    sha256 = build.batch_sha256(
        [digests[member.id] for member in members if member.id in digests]
    )

    if sha256 != batch.payload_sha256:
        # The key keeps this safe. If the first attempt was accepted, the provider
        # answers with a conflict; if it was not, these messages are the first.
        logger.warning(
            "A batch is not rendered as it was the first time.",
            extra={"batch_id": batch.id, "attempts": batch.attempts},
        )

    return OpenBatch(
        batch=batch, addressed=_addressed(members, digests), is_repeat=True
    )
