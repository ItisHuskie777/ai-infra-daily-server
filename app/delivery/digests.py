import asyncio
import math
import time
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta

from app import keys
from app import logging
from app import metrics
from app import reader_groups
from app import settings
from app.adapters.email import MAX_BATCH_MESSAGES
from app.delivery import batches
from app.delivery import build
from app.delivery import pace
from app.delivery import sending
from app.delivery._common import DeliveryContext
from app.delivery._common import pause
from app.delivery.batches import BuiltDigest
from app.delivery.batches import OpenBatch
from app.delivery.build import SummarisedEntry
from app.delivery.editions import Editions
from app.delivery.editions import Offers
from app.delivery.editions import PreparedEdition
from app.delivery.sending import Sender
from app.repositories.deliveries import LOST_CLAIMS
from app.repositories.deliveries import ClaimedDelivery
from app.repositories.deliveries import DeliveryPins
from app.repositories.recipients import Recipient
from app.repositories.system_flags import SystemFlag

logger = logging.get_logger(__name__)

# Batches of one worker that wait for the provider at the same time.
_MAX_IN_FLIGHT = 4
# For so long the breaker is waited for with digests in hand. To give them back and
# build them again costs about as much.
_SHORT_WAIT_SECONDS = 2.0
# How old the answer may be that delivery is not paused. At full rate every batch waits
# for a moment, and is not worth a statement.
_PAUSE_KNOWN_SECONDS = 1.0
_SWEEP_LIMIT = 1_000
_BATCHES_GIVEN_UP_AT_ONCE = 100
_RETRY_SECONDS = 60.0
_IDS_LOGGED = 20
_NOTHING_NEW = "nothing_new"
# Far above what the lookback of a week holds.
_SUMMARIES_KEPT = 20_000


@dataclass(frozen=True, slots=True)
class _Order:
    """All that the thread needs to make one digest."""

    delivery: ClaimedDelivery
    recipient: Recipient
    # Of the pins when there are any, or else of the reader's offer.
    edition: PreparedEdition
    unpublished: frozenset[str]
    received: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Made:
    delivery: ClaimedDelivery
    pins: DeliveryPins
    digest: build.RenderedDigest
    # The number of sections with fewer entries than their budget.
    under_budget: int


class DigestLoop:
    __slots__ = (
        "_breaker",
        "_budget",
        "_ctx",
        "_editions",
        "_in_flight",
        "_is_paused",
        "_pause_read_at",
        "_sender",
        "_stop",
        "_summarised",
        "_swept_at",
    )

    def __init__(self, ctx: DeliveryContext, stop: asyncio.Event) -> None:
        self._ctx = ctx
        self._stop = stop
        self._breaker = pace.Breaker()

        self._budget = create_budget(
            claim_seconds=ctx.timings.claim, now=time.monotonic()
        )

        self._editions = Editions(ctx)
        self._sender = Sender(ctx, self._breaker)
        # Each with the time it was launched at.
        self._in_flight: dict[asyncio.Task[None], float] = {}
        # What the summaries of the last days were written from. It never changes.
        self._summarised: dict[tuple[str, str], SummarisedEntry] = {}
        self._swept_at: float | None = None
        self._is_paused = False
        self._pause_read_at = -math.inf

    async def run(self) -> None:
        """Until the stop. Then nothing more is claimed, and the batches the provider
        already has are waited for."""

        while not self._stop.is_set():
            try:
                was_busy = await self.step()
            except Exception:
                # Claims that could not be given back run out, and count no attempt.
                logger.exception("The delivery loop failed; trying again.")
                await pause(self._stop, self._ctx.timings.after_failure)

                continue

            metrics.LAST_TICK_TIMESTAMP.set(time.time())

            if not was_busy:
                await pause(self._stop, self._ctx.timings.idle)

        await self.finish()

    async def finish(self) -> None:
        if self._in_flight:
            await asyncio.wait(self._in_flight, timeout=self._ctx.timings.stop)

    async def step(self) -> bool:
        """One round. False when there was nothing to do."""

        now = await self._ctx.database.now()
        await self._end_overdue(now)
        is_open = self._breaker.is_open(now=time.monotonic())
        metrics.BREAKER_OPEN.set(int(is_open))

        if is_open or await self._read_pause():
            return False

        if self._free_slots() == 0:
            await self._wait_for_an_answer()

            return True

        has_repeated = await self._repeat_batches(now)

        if self._free_slots() == 0:
            return True

        if self._is_paused:
            return has_repeated

        return await self._deliver(now) or has_repeated

    async def _read_pause(self) -> bool:
        self._pause_read_at = time.monotonic()
        flags = self._ctx.flags
        self._is_paused = await flags.is_set(SystemFlag.DELIVERY_PAUSED)

        return self._is_paused

    def _free_slots(self) -> int:
        if not self._breaker.is_probing:
            return max(0, _MAX_IN_FLIGHT - len(self._in_flight))

        # Requests from before it opened can hang for a minute, and their answers no
        # longer count.
        probes = sum(not self._breaker.is_older(at) for at in self._in_flight.values())

        return max(0, 1 - probes)

    async def _wait_for_an_answer(self) -> None:
        await asyncio.wait(
            self._in_flight,
            timeout=self._ctx.timings.idle,
            return_when=asyncio.FIRST_COMPLETED,
        )

    def _launch(self, opened: OpenBatch) -> None:
        task = asyncio.create_task(_send_guarded(self._sender, opened))
        self._in_flight[task] = time.monotonic()
        task.add_done_callback(self._in_flight.pop)

    async def _end_overdue(self, now: datetime) -> None:
        """Runs while delivery is paused too: a digest whose time is over is over."""

        started = time.monotonic()

        if (
            self._swept_at is not None
            and started - self._swept_at < self._ctx.timings.sweep
        ):
            return

        ended = await self._ctx.deliveries.end_overdue(
            max_attempts=settings.MAX_DELIVERY_ATTEMPTS, limit=_SWEEP_LIMIT
        )

        for delivery in ended:
            metrics.DELIVERIES.increment(state=delivery.state)

        lost = sorted(one.id for one in ended if one.error == LOST_CLAIMS)

        if len(lost) > 0:
            logger.warning(
                "Digests ended because their workers were lost every time.",
                extra={"count": len(lost), "deliveries": lost[:_IDS_LOGGED]},
            )

        while unresolved := await self._ctx.batches.claim_unresolved(
            self._ctx.worker,
            limit=_BATCHES_GIVEN_UP_AT_ONCE,
            seconds=self._ctx.timings.batch,
            created_by=now - sending.KEY_LIFETIME,
        ):
            for batch in unresolved:
                await self._sender.give_up(
                    batch, was_asked=batch.state == "sending", error="too_late"
                )

        await self._ctx.batches.forget_deleted_readers()
        # Not before: a sweep that failed is made again by the next round.
        self._swept_at = started

    async def _repeat_batches(self, now: datetime) -> bool:
        """Batches of a worker that died, whose outcome is open, or that are half of a
        refused one. Each is claimed when the rate allows it, so nothing waits between
        the claim and the request: a batch that is stored as asked for has been."""

        created_after = now - sending.KEY_LIFETIME
        has_repeated = False

        for _ in range(self._free_slots()):
            size = await self._ctx.batches.next_size(created_after=created_after)

            if size == 0 or not await self._wait_for_turn(size):
                break

            claimed = await self._ctx.batches.claim(
                self._ctx.worker,
                limit=1,
                seconds=self._ctx.timings.batch,
                created_after=created_after,
            )

            # Another worker has it. What is left is looked at in the next round.
            if len(claimed) == 0:
                break

            has_repeated = True

            for batch in claimed:
                opened = await batches.reopen(self._ctx, batch, self._editions, now=now)

                if opened is not None:
                    self._send(opened)

        return has_repeated

    def _send(self, opened: OpenBatch) -> None:
        self._budget.take(len(opened.addressed), now=time.monotonic())
        self._launch(opened)

    async def _wait_for_turn(self, messages: int) -> bool:
        """Until another request may be under way, and both rates allow it. It takes the
        request from the budget. False when the worker was stopped, delivery is paused,
        or the breaker opened for longer than a moment."""

        requests = self._ctx.requests

        while True:
            if time.monotonic() - self._pause_read_at >= _PAUSE_KNOWN_SECONDS:
                await self._read_pause()

            if self._is_paused:
                return False

            now = time.monotonic()
            closed_in = self._breaker.seconds_open(now=now)

            if self._stop.is_set() or closed_in > _SHORT_WAIT_SECONDS:
                return False

            if closed_in == 0 and self._free_slots() == 0:
                await self._wait_for_an_answer()

                continue

            wait = max(
                closed_in,
                self._budget.seconds_until(messages, now=now),
                requests.seconds_until(1, now=now),
            )

            if wait <= 0:
                requests.take(1, now=now)

                return True

            # A slow rate is waited for longer than a worker may stand still.
            metrics.LAST_TICK_TIMESTAMP.set(time.time())
            await pause(self._stop, min(wait, self._ctx.timings.idle))

    async def _deliver(self, now: datetime) -> bool:
        offers = await self._editions.offers(now)
        await self._note_deferred(offers)

        if await batches.is_cap_reached(self._ctx, now=now):
            noted = await self._ctx.deliveries.mark_capped(limit=_SWEEP_LIMIT)
            metrics.DELIVERY_DEFERRED.increment(noted, reason="daily_cap")

            return False

        claimed = await self._claim(offers)

        if len(claimed) == 0:
            return False

        try:
            await self._build_and_send(claimed, offers, now)
        except Exception:
            # What is in a batch by now is no longer held by these claims.
            await self._ctx.deliveries.release(
                claimed, delay_seconds=self._ctx.timings.after_failure
            )

            raise

        return True

    async def _build_and_send(
        self, claimed: Sequence[ClaimedDelivery], offers: Offers, now: datetime
    ) -> None:
        made = await self._make(claimed, offers, now)
        built = await self._store_builds(made)
        ready = _in_batches(built)

        for index, group in enumerate(ready):
            if not await self._wait_for_turn(len(group)):
                await self._give_back([one for rest in ready[index:] for one in rest])

                return

            opened = await batches.open_batch(self._ctx, group, now=now)

            if opened is not None:
                metrics.DELIVERIES.increment(len(opened.addressed), state="sending")
                self._send(opened)

    async def _give_back(self, built: Sequence[BuiltDigest]) -> None:
        released = await self._ctx.deliveries.release(
            [digest.delivery for digest in built], delay_seconds=0
        )

        if not self._stop.is_set() and not self._is_paused:
            metrics.DELIVERY_DEFERRED.increment(len(released), reason="breaker_open")

    async def _claim(self, offers: Offers) -> list[ClaimedDelivery]:
        if offers.regular is None and offers.canary is None:
            return []

        claimed = await self._ctx.deliveries.claim(
            self._ctx.worker,
            limit=claim_size(claim_seconds=self._ctx.timings.claim),
            seconds=self._ctx.timings.claim,
            max_attempts=settings.MAX_DELIVERY_ATTEMPTS,
            regular_due_by=None if offers.regular is None else offers.regular.due_by,
            canary_due_by=None if offers.canary is None else offers.canary.due_by,
            canary_bound=reader_groups.canary_bound(settings.CANARY_PERCENT),
        )

        metrics.DELIVERIES.increment(len(claimed), state="claimed")

        return claimed

    async def _note_deferred(self, offers: Offers) -> None:
        """Digests that wait for a fresh edition are not claimed, so waiting costs them
        no attempt."""

        is_waiting = any(
            offer is None or offer.is_stale for offer in (offers.regular, offers.canary)
        )

        if not is_waiting:
            return

        noted = await self._ctx.deliveries.mark_deferred(
            limit=_SWEEP_LIMIT,
            regular_due_by=None if offers.regular is None else offers.regular.due_by,
            canary_due_by=None if offers.canary is None else offers.canary.due_by,
            canary_bound=reader_groups.canary_bound(settings.CANARY_PERCENT),
        )

        metrics.DELIVERY_DEFERRED.increment(noted, reason="stale_edition")

    async def _make(
        self, claimed: Sequence[ClaimedDelivery], offers: Offers, now: datetime
    ) -> list[_Made]:
        ctx = self._ctx
        user_ids = [delivery.user_id for delivery in claimed]

        recipients = await ctx.recipients.read(
            user_ids, canary_bound=reader_groups.canary_bound(settings.CANARY_PERCENT)
        )

        received = await self._received(user_ids, now)
        orders: list[_Order] = []
        rebuild: list[ClaimedDelivery] = []
        ownerless: list[ClaimedDelivery] = []
        unpublished: dict[str, frozenset[str]] = {}

        for delivery in claimed:
            recipient = recipients.get(delivery.user_id)

            if recipient is None or recipient.email is None:
                ownerless.append(delivery)

                continue

            edition = await self._edition_for(delivery, recipient, offers, now)

            if edition is None:
                rebuild.append(delivery)

                continue

            # Asked again for every claim: an operator can take an event out any time.
            if edition.head.id not in unpublished:
                unpublished[edition.head.id] = await ctx.editions.unpublished_events(
                    edition.head.id
                )

            orders.append(
                _Order(
                    delivery=delivery,
                    recipient=recipient,
                    edition=edition,
                    unpublished=unpublished[edition.head.id],
                    received=tuple(received.get(delivery.user_id, ())),
                )
            )

        # The account was deleted while the digest was with the provider, which then did
        # not take it. A deletion at any other time takes the deliveries along.
        ended = await ctx.deliveries.end(
            ownerless, state="cancelled", error="not_active"
        )

        metrics.DELIVERIES.increment(len(ended), state="cancelled")
        await ctx.deliveries.requeue(rebuild)
        made = await asyncio.to_thread(self._make_all, orders)

        return await self._sort_out(made)

    async def _edition_for(
        self,
        delivery: ClaimedDelivery,
        recipient: Recipient,
        offers: Offers,
        now: datetime,
    ) -> PreparedEdition | None:
        """None when the digest that was built cannot be used any more, or the reader's
        group has changed since the claim."""

        if delivery.pins is None:
            offer = offers.canary if recipient.is_canary else offers.regular

            return None if offer is None else offer.edition

        edition = await self._editions.get(delivery.pins.edition_id)

        if (
            edition is None
            or keys.find(self._ctx.keyrings.link, delivery.pins.link_kid) is None
            or not build.can_render(delivery.pins, edition)
            or now - edition.head.published_at
            > timedelta(hours=settings.EDITION_FALLBACK_MAX_AGE_HOURS)
        ):
            return None

        return edition

    async def _received(
        self, user_ids: Sequence[str], now: datetime
    ) -> dict[str, list[str]]:
        # A day more than the lookback, since the reader's date can be ahead or behind.
        first = now - timedelta(days=settings.REPEAT_LOOKBACK_DAYS + 1)
        found: dict[str, list[str]] = {}

        for user_id, placements in await self._ctx.deliveries.received(
            user_ids, first_date=first.date().isoformat()
        ):
            found.setdefault(user_id, []).append(placements)

        await self._learn_summaries(
            {
                key
                for rows in found.values()
                for placements in rows
                for key in build.placed_events(placements)
            }
        )

        return found

    async def _learn_summaries(self, wanted: set[tuple[str, str]]) -> None:
        missing = sorted({key[0] for key in wanted if key not in self._summarised})

        for row in await self._ctx.editions.summarised_items(missing):
            self._summarised[(row.event_id, row.signature)] = SummarisedEntry(
                item_ids=build.item_ids(row.item_ids_json), title_key=row.title_key
            )

        if len(self._summarised) > _SUMMARIES_KEPT:
            self._summarised = {
                key: entry for key, entry in self._summarised.items() if key in wanted
            }

    def _make_all(
        self, orders: Sequence[_Order]
    ) -> list[tuple[ClaimedDelivery, _Made | str]]:
        """Runs in a thread, away from the event loop. A digest that cannot be made
        costs only its own reader."""

        results: list[tuple[ClaimedDelivery, _Made | str]] = []
        key = self._ctx.keyrings.link[0]

        for order in orders:
            started = time.perf_counter()

            try:
                made = _make_one(order, self._summarised, key, self._ctx.keyrings.link)
            except Exception as error:
                logger.exception(
                    "A digest could not be built.",
                    extra={"delivery_id": order.delivery.id},
                )

                results.append((order.delivery, type(error).__name__))

                continue

            metrics.DELIVERY_BUILD_SECONDS.observe(time.perf_counter() - started)
            results.append((order.delivery, _NOTHING_NEW if made is None else made))

        return results

    async def _sort_out(
        self, results: Sequence[tuple[ClaimedDelivery, _Made | str]]
    ) -> list[_Made]:
        made = [result for _, result in results if isinstance(result, _Made)]

        skipped = await self._ctx.deliveries.end(
            [delivery for delivery, result in results if result == _NOTHING_NEW],
            state="skipped",
            error=_NOTHING_NEW,
        )

        metrics.DELIVERIES.increment(len(skipped), state="skipped")
        metrics.SECTIONS_UNDER_BUDGET.increment(sum(one.under_budget for one in made))

        await self._ctx.deliveries.release(
            [
                delivery
                for delivery, result in results
                if isinstance(result, str) and result != _NOTHING_NEW
            ],
            delay_seconds=_RETRY_SECONDS,
            error="build_failed",
            is_own_fault=True,
        )

        return made

    async def _store_builds(self, made: Sequence[_Made]) -> list[BuiltDigest]:
        stored = set(
            await self._ctx.deliveries.store_builds(
                [(one.delivery, one.pins) for one in made],
                seconds=self._ctx.timings.claim,
            )
        )

        built = [
            BuiltDigest(
                delivery=one.delivery,
                edition_id=one.pins.edition_id,
                event_ids=frozenset(
                    event_id
                    for event_id, _ in build.placed_events(one.pins.placements_json)
                ),
                digest=one.digest,
            )
            for one in made
            # Another worker has the claim of the others by now.
            if one.delivery.id in stored
        ]

        metrics.DELIVERIES.increment(len(built), state="built")

        return built


def digests_per_second() -> float:
    """What this worker may send, after the share kept for confirmation and login."""

    agreed = settings.EMAIL_SENDS_PER_SECOND * (1 - settings.TRANSACTIONAL_SHARE)
    own = settings.DIGEST_SENDS_PER_SECOND or agreed

    return min(own, agreed) / settings.DELIVERY_WORKERS


def claim_size(*, claim_seconds: float) -> int:
    return pace.claim_size(
        per_second=digests_per_second(),
        claim_seconds=claim_seconds,
        largest=MAX_BATCH_MESSAGES,
    )


def create_budget(*, claim_seconds: float, now: float) -> pace.SendBudget:
    """What one worker may send, and save up while nothing is due."""

    return pace.SendBudget(
        per_second=digests_per_second(),
        # Not a full batch at any rate: a slow one is there to spread the digests.
        capacity=claim_size(claim_seconds=claim_seconds),
        now=now,
    )


def _make_one(
    order: _Order,
    summarised: Mapping[tuple[str, str], SummarisedEntry],
    key: keys.DerivedKey,
    ring: keys.Keyring,
) -> _Made | None:
    delivery = order.delivery
    pins = delivery.pins
    under_budget = 0

    if pins is None:
        chosen = build.build(
            order.recipient,
            order.edition,
            unpublished=order.unpublished,
            history=build.history_of(order.received, summarised),
            local_date=delivery.local_date,
            due_at=delivery.due_at,
            key=key,
        )

        if chosen is None:
            return None

        pins, choice = chosen
        under_budget = build.sections_under_budget(choice, order.recipient)

    digest = build.render_digest(
        pins,
        order.edition,
        delivery_id=delivery.id,
        user_id=delivery.user_id,
        local_date=delivery.local_date,
        email=order.recipient.email or "",
        key=keys.find(ring, pins.link_kid) or key,
    )

    return _Made(delivery=delivery, pins=pins, digest=digest, under_budget=under_budget)


def _in_batches(built: Sequence[BuiltDigest]) -> list[list[BuiltDigest]]:
    """Digests of one edition together, within the provider's limits."""

    groups: list[list[BuiltDigest]] = []
    size = 0

    for digest in sorted(built, key=lambda one: (one.edition_id, one.delivery.id)):
        is_full = (
            len(groups) == 0
            or groups[-1][0].edition_id != digest.edition_id
            or len(groups[-1]) == MAX_BATCH_MESSAGES
            or size + digest.digest.size > settings.EMAIL_BATCH_MAX_BYTES
        )

        if is_full:
            groups.append([])
            size = 0

        groups[-1].append(digest)
        size += digest.digest.size

    return groups


async def _send_guarded(sender: Sender, opened: OpenBatch) -> None:
    with logging.scoped(batch_id=opened.batch.id):
        try:
            await sender.send(opened)
        except Exception:
            # The batch stays as it is stored and is claimed again when its time is up.
            logger.exception("Sending a batch failed; it will be repeated.")
