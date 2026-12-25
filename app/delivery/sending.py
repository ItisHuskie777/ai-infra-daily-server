import asyncio
import time
from collections.abc import Awaitable
from collections.abc import Callable
from datetime import datetime
from datetime import timedelta

from app import logging
from app import metrics
from app.adapters.email import BatchFailure
from app.adapters.email import EmailError
from app.adapters.email import SentBatch
from app.delivery import batches
from app.delivery import payload
from app.delivery._common import DeliveryContext
from app.delivery.batches import OpenBatch
from app.delivery.pace import Breaker
from app.repositories.send_batches import SendBatch
from app.result import is_error

logger = logging.get_logger(__name__)

# The provider remembers a key for 24 hours. After that a repeat would be a new mail.
KEY_LIFETIME = timedelta(hours=23)
# How long to keep away when a quota is spent, or a key or a domain is refused.
LONG_WAIT_SECONDS = 300.0
_STORE_ATTEMPTS = 3
# A refusal says whose fault it is only if other mail is accepted about that time.
_ACCEPTED_WITHIN = timedelta(hours=1)
# The provider's names for a message that is not well formed. The adapter reports no
# more than this name, since the text of a refusal can quote the address.
_INVALID_MESSAGE = "validation_error"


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


def count_answer(outcome: SentBatch | BatchFailure, *, seconds: float) -> None:
    metrics.EMAIL_SEND_SECONDS.observe(seconds)

    if isinstance(outcome, SentBatch):
        metrics.EMAIL_BATCHES.increment(outcome="sent")
        metrics.EMAIL_PROVIDER_RESPONSES.increment(status="200")

        return

    metrics.EMAIL_BATCHES.increment(outcome=outcome.error.value)

    if outcome.status is not None:
        metrics.EMAIL_PROVIDER_RESPONSES.increment(status=str(outcome.status))

    if outcome.error is EmailError.CONFLICT:
        metrics.EMAIL_CONFLICTS.increment()


async def suppress_if_invalid(
    ctx: DeliveryContext, address: str, failure: BatchFailure, *, now: datetime
) -> bool:
    """For a message refused on its own. Without other mail accepted lately, the fault
    can be in every message, and then no address is to blame."""

    if failure.code != _INVALID_MESSAGE or not await ctx.batches.any_sent_since(
        now - _ACCEPTED_WITHIN
    ):
        return False

    await ctx.recipients.suppress_invalid(batches.address_macs(ctx, address)[0])

    return True


class Sender:
    __slots__ = ("_breaker", "_ctx")

    def __init__(self, ctx: DeliveryContext, breaker: Breaker) -> None:
        self._ctx = ctx
        self._breaker = breaker

    async def send(self, opened: OpenBatch) -> None:
        """No transaction is open while the provider works."""

        if len(opened.addressed) == 0:
            # Its edition or its readers are gone.
            await self.give_up(opened.batch, was_asked=opened.is_repeat, error="gone")

            return

        started = time.monotonic()

        outcome = await self._ctx.email.send_batch(
            opened.messages, idempotency_key=opened.batch.id
        )

        count_answer(outcome, seconds=time.monotonic() - started)

        if isinstance(outcome, SentBatch):
            self._breaker.accepted()
            await self._store(lambda: self._sent(opened, outcome))

            return

        await self._failed(opened, outcome)

    async def give_up(self, batch: SendBatch, *, was_asked: bool, error: str) -> None:
        """Ends a batch that must not be repeated. If the provider was asked, its
        digests may have gone out, so they count as sent and are not made again."""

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

    async def _sent(self, opened: OpenBatch, answer: SentBatch) -> bool:
        ctx = self._ctx
        pairs = list(zip(opened.addressed, answer.message_ids, strict=True))

        async with ctx.database.atomic():
            if not await ctx.batches.finish(opened.batch, state="sent", error=None):
                return False

            await ctx.deliveries.mark_sent(
                opened.batch.id,
                {
                    entry.delivery_id: message_id
                    for entry, message_id in pairs
                    if entry.delivery_id is not None
                },
            )

            # A member without a message in this attempt can have had one in the first.
            left = await ctx.deliveries.end_batch(
                opened.batch.id, state="unknown", error="account_changed"
            )

            now = await ctx.database.now()

        due = [entry.due_at for entry in opened.addressed if entry.due_at is not None]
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

    async def _failed(self, opened: OpenBatch, failure: BatchFailure) -> None:
        now = time.monotonic()
        wait = failure.retry_after_seconds

        match failure.error:
            case EmailError.THROTTLED:
                wait = self._breaker.failed(now=now, wait=wait)
                await self._not_accepted(opened, wait, reason="throttled")
            case EmailError.QUOTA:
                wait = self._breaker.failed(now=now, wait=wait or LONG_WAIT_SECONDS)
                await self._not_accepted(opened, wait, reason="quota")
            case EmailError.NOT_AUTHORISED | EmailError.NOT_CONFIGURED:
                wait = self._breaker.failed(now=now, wait=LONG_WAIT_SECONDS)

                logger.error(
                    "The provider refuses this service; sending stops for a while.",
                    extra={"error": failure.error, "wait_seconds": wait},
                )

                await self._not_accepted(opened, wait, reason="batch_dissolved")
            case EmailError.PERMANENT_BATCH if not opened.is_repeat or failure.code:
                await self._refused(opened, failure)
            case EmailError.CONFLICT:
                await self.give_up(opened.batch, was_asked=True, error="conflict")
            case _:
                # Also a refusal without the provider's own name for it, of a batch
                # that may have been accepted before: a proxy can have written it.
                wait = self._breaker.failed(now=now, wait=wait)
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

        if self._breaker.refused(now=time.monotonic()):
            logger.error(
                "The provider refuses every batch; sending stops for a while.",
                extra={"code": failure.code},
            )

            await self._not_accepted(
                opened, LONG_WAIT_SECONDS, reason="batch_dissolved"
            )

            return

        if len(opened.addressed) == 1:
            await self._refused_alone(opened, failure)

            return

        ids = [entry.delivery_id for entry in opened.addressed if entry.delivery_id]
        middle = (len(ids) + 1) // 2

        async def split() -> bool:
            ctx = self._ctx

            halves = {
                ctx.ids.new(): half for half in (ids[:middle], ids[middle:]) if half
            }

            async with ctx.database.atomic():
                if not await ctx.batches.finish(
                    opened.batch, state="failed", error=failure.code
                ):
                    return False

                await ctx.batches.create_pending(list(halves))

                for batch_id, half in halves.items():
                    await ctx.deliveries.move_to_batch(
                        half, source=opened.batch.id, target=batch_id
                    )

                # A member whose account has gone since had no message to move.
                left = await ctx.deliveries.end_batch(
                    opened.batch.id, state="cancelled", error="not_active"
                )

            metrics.DELIVERIES.increment(left, state="cancelled")

            return True

        await self._store(split)

    async def _refused_alone(self, opened: OpenBatch, failure: BatchFailure) -> None:
        async def end() -> bool:
            ctx = self._ctx
            now = await ctx.database.now()

            async with ctx.database.atomic():
                if not await ctx.batches.finish(
                    opened.batch, state="failed", error=failure.code
                ):
                    return False

                is_invalid = await suppress_if_invalid(
                    ctx, opened.addressed[0].message.to, failure, now=now
                )

                count = await ctx.deliveries.end_batch(
                    opened.batch.id,
                    state="failed",
                    error="invalid_address" if is_invalid else "refused",
                )

            metrics.DELIVERIES.increment(count, state="failed")

            return True

        await self._store(end)
