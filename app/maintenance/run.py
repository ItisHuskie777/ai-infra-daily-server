import asyncio
import time
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Mapping
from datetime import datetime
from datetime import timedelta
from enum import StrEnum

from pydantic import Field

from app import logging
from app.lease_heartbeat import LeaseHeartbeat
from app.maintenance import approvals
from app.maintenance import keywords
from app.maintenance import retention
from app.maintenance.batches import Batches
from app.maintenance.context import MaintenanceContext
from app.models import Model
from app.result import is_error

type Work = Callable[[MaintenanceContext, datetime, Batches], Awaitable[None]]

logger = logging.get_logger(__name__)

LEASE = "maintain"
_LEASE_DURATION = timedelta(seconds=90)
# In this order: a run record is copied before it can be removed, and what names a row
# goes before the row.
STEPS: Mapping[str, Work] = {
    "cookie_approvals": approvals.record,
    "pool_keywords": keywords.recount,
    "sign_in_records": retention.sign_in_records,
    "outbox": retention.outbox,
    "users": retention.users,
    "deliveries": retention.deliveries,
    "placements": retention.placements,
    "send_batches": retention.send_batches,
    "holds": retention.holds,
    "email_events": retention.email_events,
    "editions": retention.editions,
    "event_summaries": retention.event_summaries,
    "item_texts": retention.item_texts,
    "content_rows": retention.content_rows,
    "run_records": retention.run_records,
    "audit_log": retention.audit_log,
}


class MaintenanceOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    # At least one step did not end; the others did their work.
    FAILED = "failed"
    CANCELLED = "cancelled"
    LEASE_HELD = "lease_held"


class StepFigures(Model):
    is_done: bool
    rows: int
    seconds: float
    # Of one batch, which is one transaction or a read and one.
    longest_batch_seconds: float


class MaintenanceFigures(Model):
    """`runs.detail` of a maintenance run, as JSON."""

    outcome: MaintenanceOutcome
    steps: dict[str, StepFigures] = Field(default_factory=dict)


async def _run_step(
    ctx: MaintenanceContext,
    run_id: str,
    name: str,
    *,
    is_lost: Callable[[], bool],
) -> StepFigures:
    batches = Batches(is_lost)
    started = time.perf_counter()
    is_done = False

    try:
        await ctx.runs.set_stage(run_id, name)
        await STEPS[name](ctx, await ctx.database.now(), batches)
        is_done = not is_lost()
    except Exception as error:
        # NOTE: The text of the error is left out: a database quotes the row it refuses,
        # which can hold an address or a keyword.
        logger.error(
            "Maintenance step failed.",
            extra={
                "step": name,
                "error": type(error).__name__,
                "frames": logging.frames(error),
            },
        )

    figures = StepFigures(
        is_done=is_done,
        rows=batches.rows,
        seconds=round(time.perf_counter() - started, 3),
        longest_batch_seconds=batches.longest_seconds,
    )

    logger.info("Maintenance step ended.", extra={"step": name, **figures.model_dump()})

    return figures


async def _work(
    ctx: MaintenanceContext,
    run_id: str,
    is_lost: Callable[[], bool],
    steps: dict[str, StepFigures],
) -> MaintenanceOutcome:
    for name in STEPS:
        if is_lost():
            return MaintenanceOutcome.FAILED

        steps[name] = await _run_step(ctx, run_id, name, is_lost=is_lost)

    if all(figures.is_done for figures in steps.values()):
        return MaintenanceOutcome.SUCCEEDED

    return MaintenanceOutcome.FAILED


async def _hold_lease(
    ctx: MaintenanceContext, run_id: str, is_lost: Callable[[], bool]
) -> MaintenanceFigures:
    await ctx.runs.start(run_id)
    steps: dict[str, StepFigures] = {}
    outcome = MaintenanceOutcome.FAILED

    try:
        outcome = await _work(ctx, run_id, is_lost, steps)
    except asyncio.CancelledError:
        outcome = MaintenanceOutcome.CANCELLED
        logger.warning("The maintenance run was cancelled.")

        raise
    finally:
        figures = MaintenanceFigures(outcome=outcome, steps=steps)

        await ctx.runs.finish(
            run_id, outcome=outcome.value, detail=figures.model_dump_json()
        )

    return figures


async def run_maintenance(ctx: MaintenanceContext) -> MaintenanceFigures:
    """Every step is safe to repeat and to stop between two batches, so a run that ends
    early is made good by the next one. Of two runs at once the second does nothing."""

    run_id = ctx.ids.new()

    with logging.scoped(run_id=run_id):
        lease = await ctx.leases.acquire(LEASE, holder=run_id, duration=_LEASE_DURATION)

        if is_error(lease):
            logger.info("Another maintenance run is at work.")

            return MaintenanceFigures(outcome=MaintenanceOutcome.LEASE_HELD)

        try:
            async with LeaseHeartbeat(
                lease, connect=ctx.connect, duration=_LEASE_DURATION
            ) as heartbeat:
                return await _hold_lease(ctx, run_id, lambda: heartbeat.is_lost)
        finally:
            await ctx.leases.release(lease)
