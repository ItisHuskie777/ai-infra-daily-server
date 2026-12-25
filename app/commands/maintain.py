import argparse
import asyncio
import signal

from app.commands import _common
from app.maintenance import context
from app.maintenance import run as maintenance
from app.maintenance.run import MaintenanceOutcome


async def run(args: argparse.Namespace) -> int:
    """SIGTERM ends the work after the statement that is running, and the lease is given
    back. The next run goes on from there."""

    task = asyncio.current_task()
    assert task is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    ctx = context.default(_common.open_database)

    try:
        figures = await maintenance.run_maintenance(ctx)
    finally:
        await ctx.close()

    for name, step in figures.steps.items():
        state = "" if step.is_done else ", NOT DONE"
        print(f"{name}: {step.rows} row(s) in {step.seconds:.1f} s{state}")

    print(f"aid maintain: {figures.outcome}")

    return (
        _common.FAILED if figures.outcome is MaintenanceOutcome.FAILED else _common.OK
    )
