import asyncio
import random
import time

from app import logging
from app import metrics
from app.delivery import watch
from app.delivery._common import DeliveryContext
from app.delivery._common import pause
from app.delivery.digests import DigestLoop
from app.delivery.enqueue import Enqueuer
from app.delivery.figures import FiguresLoop
from app.delivery.outbox import OutboxLoop

logger = logging.get_logger(__name__)


async def _tick(ctx: DeliveryContext, stop: asyncio.Event) -> None:
    """Queues the digests that are due. Workers that start together do not tick
    together."""

    enqueuer = Enqueuer(ctx)
    # No secret depends on this number.
    await pause(stop, random.uniform(0, ctx.timings.tick))  # nosec B311

    while not stop.is_set():
        try:
            await watch.pause_if_unwelcome(ctx)
            await enqueuer.tick()
            metrics.LAST_ENQUEUE_TIMESTAMP.set(time.time())
        except Exception:
            logger.exception("Queueing the digests failed; trying again.")

        await pause(stop, ctx.timings.tick)


async def work(ctx: DeliveryContext, stop: asyncio.Event) -> None:
    """Runs until the stop, and returns when nothing of this worker is under way. Each
    loop goes on when another one fails: a login mail does not wait for a digest."""

    logger.info("Delivery worker started.", extra={"worker": ctx.worker})

    async with asyncio.TaskGroup() as loops:
        loops.create_task(_tick(ctx, stop))
        loops.create_task(DigestLoop(ctx, stop).run())
        loops.create_task(OutboxLoop(ctx, stop).run())
        loops.create_task(FiguresLoop(ctx, stop).run())

    logger.info("Delivery worker stopped.", extra={"worker": ctx.worker})
