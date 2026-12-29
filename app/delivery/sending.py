import asyncio
import time
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta

from app import logging
from app import metrics
from app.adapters.email import BatchFailure
from app.adapters.email import EmailError
from app.adapters.email import SentBatch
from app.delivery import payload
from app.delivery._common import DeliveryContext
from app.delivery.batches import OpenBatch
from app.delivery.pace import Breaker
from app.repositories.send_batches import SendBatch
from app.result import is_error

logger = logging.get_logger(__name__)

# The provider remembers a key for 24 hours. After that a repeat would be a new mail.
KEY_LIFETIME = timedelta(hours=23)
_STORE_ATTEMPTS = 3
_FIRST_WAIT_AFTER_REFUSAL = 60.0
_LONGEST_WAIT_AFTER_REFUSAL = 1_800.0


async def stored(ctx: DeliveryContext, action: Callable[[], Awaitable[bool]]) -> bool:
    """Stores the outcome of a request. When the database fails, nobody knows whether
    the change took effect, so it is made again: each names the claim, and one that did
    take effect ended the claim, so the second changes nothing. False when this call
    changed nothing it knows of; what is still claimed is claimed again when its time
    is up."""

    for attempt in range(1, _STORE_ATTEMPTS + 1):
        outcome = await ctx.database.attempt(action)

        if not is_error(outcome):
            return outcome

        if attempt < _STORE_ATTEMPTS:
            logger.error(
                "The outcome of a request could not be stored; trying again.",
                extra={"attempt": attempt},
            )

            await asyncio.sleep(ctx.timings.idle * attempt)

    logger.error("The outcome of a request is not stored; it will be asked for again.")

    return False


def wait_after_refusal(attempts: int) -> float:
    return min(
        _FIRST_WAIT_AFTER_REFUSAL * 2.0 ** min(attempts - 1, 10),
        _LONGEST_WAIT_AFTER_REFUSAL,
    )


def count_refusals() -> None:
    """The breaker opened because everything is refused. For whoever is called, that is
    an account the provider does not serve, whatever name it gave the refusals."""

    metrics.EMAIL_BATCHES.increment(outcome=EmailError.NOT_AUTHORISED.value)


def count_answer(
    outcome: SentBatch | BatchFailure, *, seconds: float, was_reduced: bool = False
) -> None:
    metrics.EMAIL_SEND_SECONDS.observe(seconds)

    if isinstance(outcome, SentBatch):
        metrics.EMAIL_BATCHES.increment(outcome="sent")
        metrics.EMAIL_PROVIDER_RESPONSES.increment(status="200")

        return

    metrics.EMAIL_BATCHES.increment(outcome=outcome.error.value)

    if outcome.status is not None:
        metrics.EMAIL_PROVIDER_RESPONSES.increment(status=str(outcome.status))

    # A batch that lost a reader since it was asked for has other bytes on purpose.
    if outcome.error is EmailError.CONFLICT and not was_reduced:
        metrics.EMAIL_CONFLICTS.increment()


class Sender:
    __slots__ = ("_accepted_at", "_breaker", "_ctx")

    def __init__(self, ctx: DeliveryContext, breaker: Breaker) -> None:
        self._ctx = ctx
        self._breaker = breaker
        # When this process last made a request that was accepted, by the clock of the
        # database. Another process may have another key.
        self._accepted_at: datetime | None = None

    async def send(self, opened: OpenBatch) -> None:
        """No transaction is open while the provider works."""

        if len(opened.addressed) == 0:
            await self.give_up(
                opened.batch, was_asked=opened.is_repeat, error=opened.problem
            )

            return

        started = time.monotonic()

        outcome = await self._ctx.email.send_batch(
            opened.messages, idempotency_key=opened.batch.id
        )

        count_answer(
            outcome,
            seconds=time.monotonic() - started,
            was_reduced=opened.is_reduced,
        )

        if isinstance(outcome, SentBatch):
            self._breaker.accepted()
            await self._store(lambda: self._sent(opened, outcome, started))

            return

        await self._failed(opened, outcome, asked_at=started)

    async def give_up(self, batch: SendBatch, *, was_asked: bool, error: str) -> None:
        """Ends a batch that must not be repeated. If the provider was asked, its
        digests may have gone out, so they end as `unknown` and are not made again."""

        state = "unknown" if was_asked else "expired"

        async def end() -> bool:
            async with self._ctx.database.atomic():
                if not await self._ctx.batches.finish(
                    batch, state="unknown" if was_asked else "dissolved", error=error
                ):
                    return False

                ended = await self._ctx.deliveries.end_batch(
                    batch.id, state=state, error=error
                )

            metrics.DELIVERIES.increment(ended, state=state)

            return True

        if await self._store(end) and was_asked:
            metrics.EMAIL_BATCHES.increment(outcome="unknown")

            logger.error(
                "Batch ended without a known outcome.",
                extra={"batch_id": batch.id, "error": error},
            )

    async def _store(self, action: Callable[[], Awaitable[bool]]) -> bool:
        return await stored(self._ctx, action)

    async def _sent(
        self, opened: OpenBatch, answer: SentBatch, asked_at: float
    ) -> bool:
        ctx = self._ctx
        pairs = list(zip(opened.addressed, answer.message_ids, strict=True))

        async with ctx.database.atomic():
            if not await ctx.batches.finish(opened.batch, state="sent", error=None):
                return False

            await ctx.deliveries.mark_sent(
                opened.batch.id,
                {entry.delivery_id: message_id for entry, message_id in pairs},
            )

            # A member without a message in this attempt can have had one in the first.
            left = await ctx.deliveries.end_batch(
                opened.batch.id, state="unknown", error="account_changed"
            )

            now = await ctx.database.now()

        self._accepted_at = now - timedelta(seconds=time.monotonic() - asked_at)
        due = [entry.due_at for entry in opened.addressed]
        metrics.DELIVERIES.increment(len(due), state="sent")
        metrics.DELIVERIES.increment(left, state="unknown")

        logger.info(
            "Batch sent.",
            extra={
                "batch_id": opened.batch.id,
                "deliveries": len(due),
                "unknown": left,
                "attempts": opened.batch.attempts,
            },
        )

        for due_at in due:
            metrics.DELIVERY_LATENESS_SECONDS.observe(
                max(0.0, (now - due_at).total_seconds())
            )

        return True

    async def _failed(
        self, opened: OpenBatch, failure: BatchFailure, *, asked_at: float
    ) -> None:
        now = time.monotonic()
        wait = failure.retry_after_seconds
        breaker = self._breaker

        match failure.error:
            case EmailError.THROTTLED:
                wait = breaker.throttled(now=now, asked_at=asked_at, wait=wait)
                await self._not_accepted(opened, wait, reason="throttled")
            case EmailError.QUOTA:
                wait = breaker.stopped(now=now, wait=wait)
                await self._not_accepted(opened, wait, reason="quota")
            case EmailError.NOT_AUTHORISED | EmailError.NOT_CONFIGURED:
                wait = breaker.stopped(now=now)

                logger.error(
                    "The provider refuses this service; sending stops for a while.",
                    extra={"error": failure.error, "wait_seconds": wait},
                )

                await self._not_accepted(opened, wait, reason="batch_dissolved")
            case EmailError.UNREACHABLE:
                wait = breaker.failed(now=now, asked_at=asked_at)
                await self._not_accepted(opened, wait, reason="unreachable")
            case EmailError.PERMANENT_BATCH:
                await self._refused(opened, failure)
            case EmailError.CONFLICT:
                await self.give_up(
                    opened.batch,
                    was_asked=True,
                    error="reader_left" if opened.is_reduced else "conflict",
                )
            case _:
                wait = breaker.failed(now=now, asked_at=asked_at, wait=wait)
                await self._repeat_later(opened, wait, error=failure.error)

    async def _repeat_later(
        self, opened: OpenBatch, wait: float, *, error: EmailError
    ) -> None:
        packed = await asyncio.to_thread(payload.pack, opened.messages)

        await self._store(
            lambda: self._ctx.batches.retry_later(
                opened.batch, payload=packed, delay_seconds=wait, error=error
            )
        )

    async def _not_accepted(
        self, opened: OpenBatch, wait: float, *, reason: str
    ) -> None:
        """The provider took nothing this time. If it cannot have taken the batch
        before either, the batch is dissolved, and its readers are looked at again when
        the digests are put into another one. Otherwise only its own key can tell."""

        if opened.is_repeat:
            packed = await asyncio.to_thread(payload.pack, opened.messages)

            await self._store(
                lambda: self._ctx.batches.retry_later(
                    opened.batch, payload=packed, delay_seconds=wait, error=reason
                )
            )

            return

        async def dissolve() -> bool:
            async with self._ctx.database.atomic():
                if not await self._ctx.batches.finish(
                    opened.batch, state="dissolved", error=reason
                ):
                    return False

                count = await self._ctx.deliveries.leave_batch(
                    opened.batch.id, delay_seconds=wait, keep_pins=True, error=reason
                )

            metrics.DELIVERY_DEFERRED.increment(count, reason=reason)

            return True

        await self._store(dissolve)

    async def _refused(self, opened: OpenBatch, failure: BatchFailure) -> None:
        """A message in the batch is at fault, so halves find out which."""

        now = time.monotonic()

        if self._breaker.refused(now=now):
            count_refusals()

            logger.error(
                "The provider refuses every batch; sending stops for a while.",
                extra={"code": failure.code},
            )

            wait = self._breaker.seconds_open(now=now)
            await self._not_accepted(opened, wait, reason="batch_dissolved")

            return

        wait = wait_after_refusal(opened.batch.attempts)

        if opened.is_repeat:
            # NOTE: Never in halves. The first attempt may have been accepted, and a
            # half has a key the provider does not know.
            await self._repeat_later(opened, wait, error=failure.error)

            return

        ids = [entry.delivery_id for entry in opened.addressed]

        if len(ids) > 1:
            middle = (len(ids) + 1) // 2
            await self._split(opened, failure, [ids[:middle], ids[middle:]])
        elif self._is_to_blame(opened):
            await self._refused_alone(opened, failure)
        else:
            await self._ask_again(opened, failure, ids, delay_seconds=wait)

    def _is_to_blame(self, opened: OpenBatch) -> bool:
        """Whether a message that was refused alone is at fault. Only if this process
        has had other mail accepted since the message was first on its own. Otherwise
        the key or the domain may be."""

        return (
            self._accepted_at is not None
            and self._accepted_at > opened.batch.created_at
        )

    async def _split(
        self,
        opened: OpenBatch,
        failure: BatchFailure,
        parts: Sequence[Sequence[str]],
    ) -> None:
        """Into batches with keys of their own, since nothing was accepted."""

        batches = {self._ctx.ids.new(): part for part in parts}

        await self._replace(
            opened,
            failure,
            batches,
            create=lambda: self._ctx.batches.create_pending(list(batches)),
        )

    async def _ask_again(
        self,
        opened: OpenBatch,
        failure: BatchFailure,
        ids: Sequence[str],
        *,
        delay_seconds: float,
    ) -> None:
        """Under a new key, for a provider that remembers its refusals."""

        batch_id = self._ctx.ids.new()

        await self._replace(
            opened,
            failure,
            {batch_id: ids},
            create=lambda: self._ctx.batches.create_again(
                opened.batch, batch_id, delay_seconds=delay_seconds
            ),
        )

    async def _replace(
        self,
        opened: OpenBatch,
        failure: BatchFailure,
        batches: Mapping[str, Sequence[str]],
        *,
        create: Callable[[], Awaitable[None]],
    ) -> None:
        async def replace() -> bool:
            ctx = self._ctx

            async with ctx.database.atomic():
                if not await ctx.batches.finish(
                    opened.batch, state="failed", error=failure.code
                ):
                    return False

                await create()

                for batch_id, part in batches.items():
                    await ctx.deliveries.move_to_batch(
                        part, source=opened.batch.id, target=batch_id
                    )

                # A member whose account has gone since had no message to move.
                left = await ctx.deliveries.end_batch(
                    opened.batch.id, state="cancelled", error="not_active"
                )

            metrics.DELIVERIES.increment(left, state="cancelled")

            return True

        await self._store(replace)

    async def _refused_alone(self, opened: OpenBatch, failure: BatchFailure) -> None:
        """Ends the digest and says nothing about the address: whether that works is
        for the bounces to tell."""

        async def end() -> bool:
            ctx = self._ctx

            async with ctx.database.atomic():
                if not await ctx.batches.finish(
                    opened.batch, state="failed", error=failure.code
                ):
                    return False

                count = await ctx.deliveries.end_batch(
                    opened.batch.id, state="failed", error="refused"
                )

            metrics.DELIVERIES.increment(count, state="failed")

            return True

        await self._store(end)
