from collections.abc import Sequence
from datetime import datetime

from app import settings
from app.context import AbstractContext
from app.models import SOURCE_WEIGHT_MAX
from app.models import SOURCE_WEIGHT_MIN
from app.models import Model
from app.pipeline import schedule
from app.repositories import Lease
from app.result import is_success


class Violation(Model):
    """One stored fact that breaks an invariant. `invariant` is the id that
    `docs/requirements.md` uses (I2 to I6), so a log record, a line of `aid verify` and
    a failing test name the same rule."""

    invariant: str
    detail: str

    def line(self) -> str:
        return f"{self.invariant}: {self.detail}"


async def items_sent_twice(ctx: AbstractContext) -> list[Violation]:
    """I2: no item is in two digests whose status is `sent`. Holds at every moment."""

    return [
        Violation(
            invariant="I2",
            detail=f"item {repeated.item_id} is in {repeated.digests} sent digests",
        )
        for repeated in await ctx.digests.items_in_several_sent_digests()
    ]


async def _holder_at_work(
    ctx: AbstractContext, lease: Lease | None, now: datetime
) -> str | None:
    """The run that is at work, if one is: the holder of a live lease whose record
    has no end. The record may not exist yet, since a run takes the lease before the
    schedule lets it start."""

    if lease is None or lease.expires_at < now:
        return None

    record = await ctx.runs.find_by_id(lease.holder)

    if is_success(record) and record.finished_at is not None:
        return None

    return lease.holder


async def lease_left(
    ctx: AbstractContext,
    *,
    now: datetime,
    idle: bool,
    ended: Sequence[str] = (),
) -> list[Violation]:
    """I3: the lease is held only by a run that is at work.

    `idle` says that no run can be at work, which a test knows and a command run
    against a live database does not; then any lease is a violation. Otherwise a
    lease is one when it has run out, when the record of its holder has an end, or
    when its holder is in `ended`, the runs the caller knows to be over."""

    lease = await ctx.runs.lease()

    if lease is None:
        return []

    if idle:
        return [Violation(invariant="I3", detail=f"lease still held by {lease.holder}")]

    if lease.expires_at < now:
        return [
            Violation(
                invariant="I3",
                detail=f"the lease of {lease.holder} ran out and was not released",
            )
        ]

    if lease.holder in ended or await _holder_at_work(ctx, lease, now) is None:
        return [
            Violation(
                invariant="I3",
                detail=f"the lease is still held by {lease.holder}, which has ended",
            )
        ]

    return []


async def live_lease(ctx: AbstractContext, *, now: datetime) -> list[Violation]:
    """I3 after a killed run: the lease it left may still be stored, and it must have
    run out, so that the next run can take it."""

    lease = await ctx.runs.lease()

    if lease is None or lease.expires_at < now:
        return []

    return [Violation(invariant="I3", detail=f"lease still live for {lease.holder}")]


async def unfinished_runs(
    ctx: AbstractContext, *, now: datetime, idle: bool
) -> list[Violation]:
    """I4: no run is left without an end. Unless `idle`, the run that holds a live
    lease is at work and is not counted."""

    at_work = None if idle else await _holder_at_work(ctx, await ctx.runs.lease(), now)

    return [
        Violation(invariant="I4", detail=f"run {record.id} has no end")
        for record in await ctx.runs.list_unfinished()
        if record.id != at_work
    ]


async def too_many_attempts(
    ctx: AbstractContext, *, day_start: datetime, forced_runs: int
) -> list[Violation]:
    """I5: at most `MAX_DAILY_DELIVERY_ATTEMPTS` failed runs since `day_start`, forced
    runs aside. A run record does not say whether the run was forced, so the caller
    says how many were."""

    failures = await ctx.runs.count_failed_since(day_start)

    if failures > settings.MAX_DAILY_DELIVERY_ATTEMPTS + forced_runs:
        return [Violation(invariant="I5", detail=f"{failures} failed runs today")]

    return []


async def weights_out_of_range(ctx: AbstractContext) -> list[Violation]:
    """I6: every source weight is inside its range. Holds at every moment."""

    outside = await ctx.sources.weights_outside(
        minimum=SOURCE_WEIGHT_MIN, maximum=SOURCE_WEIGHT_MAX
    )

    return [
        Violation(
            invariant="I6",
            detail=f"source {found.source_id} has weight {found.weight}",
        )
        for found in outside
    ]


async def check_after_run(ctx: AbstractContext, *, run_id: str) -> list[Violation]:
    """What a run checks when it is over, in the order of the invariants. Another
    process may have started a run by now, so a lease is taken to be that run's
    unless it is this run's own. I5 is left out: this run does not know how many of
    the day's failures were forced."""

    now = ctx.clock.now()

    return [
        *await items_sent_twice(ctx),
        *await lease_left(ctx, now=now, idle=False, ended=(run_id,)),
        *await unfinished_runs(ctx, now=now, idle=False),
        *await weights_out_of_range(ctx),
    ]


async def check_at_rest(ctx: AbstractContext, *, forced_runs: int) -> list[Violation]:
    """Every invariant that is a statement about the stored state, for a database
    that a run may be working on at this moment."""

    now = ctx.clock.now()
    profile = await ctx.preferences.profile()
    day_start = schedule.start_of_local_day(profile.timezone, now)

    return [
        *await items_sent_twice(ctx),
        *await lease_left(ctx, now=now, idle=False),
        *await unfinished_runs(ctx, now=now, idle=False),
        *await too_many_attempts(ctx, day_start=day_start, forced_runs=forced_runs),
        *await weights_out_of_range(ctx),
    ]
