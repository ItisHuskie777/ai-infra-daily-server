"""Checks of the stored state that must hold whatever happened before. Each returns the
violations it found as text, so a failing state machine shows which rule broke.

I2 to I6 are statements about the stored state alone, and the service makes them
itself (`app/pipeline/verify.py`, QA7): `aid verify` on the server and every run at
its end. The functions here only call those, so a walk, a machine and a system test
check what the service checks and no second wording of a rule can drift from the
first. I1 and the inbox form of I2 compare the stored state with what the email
provider received. The service has no record of that, so they stay test code."""

from datetime import datetime

from app.adapters.database import ImplementsDatabase
from app.adapters.database import Row
from app.context import AbstractContext
from app.pipeline import verify
from app.pipeline.verify import Violation
from tests.fakes.email import RecordingEmail


def _lines(violations: list[Violation]) -> list[str]:
    return [violation.line() for violation in violations]


async def snapshot(
    database: ImplementsDatabase, tables: tuple[str, ...]
) -> dict[str, list[Row]]:
    """Every row of the named tables, to compare before and after a step that must
    change nothing."""

    return {
        table: await database.fetch_all(f"SELECT * FROM {table} ORDER BY 1, 2")
        for table in tables
    }


async def items_sent_twice(ctx: AbstractContext) -> list[str]:
    """I2 (FR2.2, QA3): no item id is in two digests whose status is `sent`."""

    return _lines(await verify.items_sent_twice(ctx))


async def lease_left_behind(ctx: AbstractContext) -> list[str]:
    """I3 (S1): the lease table is empty once `run_pipeline` has returned or raised.
    A test knows that no run is at work, so any lease is one left behind."""

    return _lines(await verify.lease_left(ctx, now=ctx.clock.now(), idle=True))


async def live_lease(ctx: AbstractContext, now: datetime) -> list[str]:
    """I3 after a killed run: the lease it left may still be in the table, and it must
    have run out, so the next run can take it."""

    return _lines(await verify.live_lease(ctx, now=now))


async def unfinished_runs(ctx: AbstractContext) -> list[str]:
    """I4: no run is left without an end once a later run has finished."""

    return _lines(await verify.unfinished_runs(ctx, now=ctx.clock.now(), idle=True))


async def failed_runs_since(ctx: AbstractContext, day_start: datetime) -> int:
    return await ctx.runs.count_failed_since(day_start)


async def too_many_attempts(
    ctx: AbstractContext, day_start: datetime, *, forced_runs: int
) -> list[str]:
    """I5 (FR7.1): at most three failed runs in a local day, forced runs aside."""

    return _lines(
        await verify.too_many_attempts(
            ctx, day_start=day_start, forced_runs=forced_runs
        )
    )


async def weights_out_of_range(ctx: AbstractContext) -> list[str]:
    """I6: every source weight is inside [0.2, 2.0]."""

    return _lines(await verify.weights_out_of_range(ctx))


async def sent_without_email(
    database: ImplementsDatabase, email: RecordingEmail
) -> list[str]:
    """I1 (FR7.1): a digest recorded as sent was accepted by the provider, and the
    provider never delivered one digest twice."""

    rows = await database.fetch_all(
        "SELECT id FROM digests WHERE delivery_status = 'sent'"
    )

    delivered = email.delivered_keys

    problems = [
        f"I1: digest {row['id']} is recorded as sent and was never delivered"
        for row in rows
        if str(row["id"]) not in delivered
    ]

    if len(delivered) != len(set(delivered)):
        problems.append("I1: one digest was delivered twice")

    return problems


async def items_delivered_twice(
    database: ImplementsDatabase, email: RecordingEmail
) -> list[str]:
    """The owner's view of I2: no item is in two digests that reached the inbox,
    whatever status the service recorded for them."""

    delivered = email.delivered_keys

    if len(delivered) < 2:
        return []

    marks = ",".join("?" * len(delivered))

    rows = await database.fetch_all(
        "SELECT listed.value AS item_id, COUNT(DISTINCT de.digest_id) AS digests "
        "FROM digest_events de, json_each(de.item_ids_json) AS listed "
        f"WHERE de.digest_id IN ({marks}) GROUP BY listed.value "
        "HAVING COUNT(DISTINCT de.digest_id) > 1",
        tuple(delivered),
    )

    return [
        f"inbox: item {row['item_id']} reached the owner in {row['digests']} digests"
        for row in rows
    ]
