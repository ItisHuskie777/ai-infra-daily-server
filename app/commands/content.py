import argparse
import asyncio
import signal
from datetime import UTC
from datetime import datetime
from datetime import timedelta

from app import logging
from app.adapters import child
from app.commands import _common
from app.content import context as content_context
from app.content import run as content_run
from app.content_figures import ContentOutcome

logger = logging.get_logger(__name__)

_FAILURES = frozenset(
    {ContentOutcome.LEASE_LOST, ContentOutcome.DEADLINE, ContentOutcome.CRASHED}
)


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--once", action="store_true", help="run once and exit, as the timer does"
    )

    parser.add_argument(
        "--dry-run", action="store_true", help="assemble an edition but publish nothing"
    )


def until_next_hour(now: datetime) -> timedelta:
    start = now.replace(minute=0, second=0, microsecond=0)

    return start + timedelta(hours=1) - now


async def _run_once(*, dry_run: bool) -> int:
    ctx = content_context.default(_common.open_database)

    try:
        result = await content_run.run_content(ctx, dry_run=dry_run)
    finally:
        await ctx.close()

    figures = result.figures

    print(
        f"{figures.outcome}: {figures.entries} entries, "
        f"{figures.summaries_written} summaries written, "
        f"{figures.summaries_reused} reused, {figures.summaries_failed} failed"
    )

    for reason in figures.reasons:
        print(f"  {reason}")

    return _common.FAILED if figures.outcome in _FAILURES else _common.OK


async def _run_every_hour(*, dry_run: bool) -> int:
    """Every run has a context of its own, so the embedding model is not kept in memory
    from one hour to the next."""

    try:
        while True:
            try:
                await _run_once(dry_run=dry_run)
            except Exception:
                logger.exception("A content run did not start; the next hour tries.")

            await asyncio.sleep(until_next_hour(datetime.now(UTC)).total_seconds())
    except asyncio.CancelledError:
        logger.info("Stopped between or during content runs.")

        return _common.OK


async def run(args: argparse.Namespace) -> int:
    """SIGTERM cancels the work, and a run that is cancelled records that and gives its
    lease back. That is the normal end of the loop, and an interruption of `--once`."""

    child.adopt_orphans()
    task = asyncio.current_task()
    assert task is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)

    if args.once:
        return await _run_once(dry_run=args.dry_run)

    return await _run_every_hour(dry_run=args.dry_run)
