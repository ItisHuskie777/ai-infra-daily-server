import asyncio
import math
from datetime import datetime

import pydantic

from app import failover
from app import logging
from app import metrics
from app.content_figures import ContentFigures
from app.delivery import batches
from app.delivery._common import DeliveryContext
from app.delivery._common import pause
from app.repositories.delivery_figures import FinishedRun

logger = logging.get_logger(__name__)


def _age(now: datetime, moment: datetime | None) -> float:
    return 0.0 if moment is None else max(0.0, (now - moment).total_seconds())


def _figures_of(run: FinishedRun) -> ContentFigures | None:
    """None for a run that ended without writing any, or wrote them in another form."""

    if run.detail is None:
        return None

    try:
        return ContentFigures.model_validate_json(run.detail)
    except pydantic.ValidationError:
        # NOTE: Pydantic reports an invalid document by raising.
        return None


def _export_run(run: FinishedRun) -> None:
    figures = _figures_of(run)

    if figures is None:
        metrics.CONTENT_RUNS.increment(outcome=run.outcome)

        return

    metrics.CONTENT_RUNS.increment(outcome=figures.outcome.value)

    if figures.outcome.value == "lease_lost":
        metrics.LEASE_LOST.increment(name="content")

    for stage, seconds in figures.stage_seconds.items():
        metrics.CONTENT_STAGE_SECONDS.observe(seconds, stage=stage)

    for stage, calls in figures.llm_calls.items():
        for outcome, count in calls.items():
            metrics.LLM_CALLS.increment(count, stage=stage, outcome=outcome)

    for kind, tokens in figures.llm_tokens.items():
        metrics.LLM_TOKENS.increment(tokens, kind=kind)

    # A run that ended early has no ratio to speak of.
    if figures.entries > 0:
        metrics.LLM_FALLBACK_RATIO.set(figures.fallback_ratio)
        metrics.KEYWORDS_NOT_ADMITTED.set(figures.keywords_not_admitted)


class FiguresLoop:
    __slots__ = ("_ctx", "_seen_until", "_stop")

    def __init__(self, ctx: DeliveryContext, stop: asyncio.Event) -> None:
        self._ctx = ctx
        self._stop = stop
        # Runs that finished before this worker started are not counted: its counters
        # begin at zero, and a restart would otherwise count them again.
        self._seen_until: datetime | None = None

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.refresh()
            except Exception:
                logger.exception("The figures could not be read; trying again.")

            await pause(self._stop, self._ctx.timings.figures)

    async def refresh(self) -> None:
        # First: while commits hang, what follows can fail for want of a connection.
        confirms = await self._ctx.database.confirms_commits()
        metrics.DB_COMMITS_HANG.set(int(not confirms))
        now = await self._ctx.database.now()
        await self._read_queues(now)
        await self._read_content(now)
        await self._read_maintenance(now)
        server = await self._ctx.database.server_state()
        metrics.DB_FAILOVER_UNSAFE.set(int(failover.loses_commits(server)))

        for state in await self._ctx.flags.list_all():
            metrics.FLAG.set(int(state.is_set), name=state.flag.value)

    async def _read_queues(self, now: datetime) -> None:
        figures = self._ctx.figures
        counts = await figures.open_deliveries()

        for state in metrics.OPEN_DELIVERY_STATES:
            metrics.DELIVERY_QUEUE_DEPTH.set(counts.get(state, 0), state=state)

        oldest = await figures.oldest_claimable()
        metrics.DELIVERY_OLDEST_QUEUED_SECONDS.set(_age(now, oldest))

        is_held = oldest is not None and await batches.is_cap_reached(
            self._ctx, now=now
        )

        metrics.DELIVERY_HELD_BY_CAP.set(int(is_held))
        waiting = await figures.waiting_mail()
        metrics.OUTBOX_DEPTH.set(waiting.count)
        metrics.OUTBOX_OLDEST_SECONDS.set(_age(now, waiting.oldest_at))

    async def _read_content(self, now: datetime) -> None:
        figures = self._ctx.figures
        edition = await figures.newest_edition()

        # Without an edition the age is infinite, so that its alert is raised.
        metrics.EDITION_AGE_SECONDS.set(
            math.inf if edition is None else _age(now, edition.published_at)
        )

        metrics.EDITION_ENTRIES.set(0 if edition is None else edition.entry_count)
        published = await figures.last_publication()

        if published is not None:
            metrics.LAST_CONTENT_SUCCESS_TIMESTAMP.set(published.timestamp())

        if self._seen_until is None:
            self._seen_until = now

        for state, count in (await figures.odd_sources()).items():
            metrics.ODD_SOURCES.set(count, state=state)

        for run in await figures.content_runs_after(self._seen_until):
            _export_run(run)
            self._seen_until = run.finished_at

    async def _read_maintenance(self, now: datetime) -> None:
        """Where none has succeeded yet, the time counts from the installation: a new
        one has a day like any other, and one whose job never works is noticed."""

        figures = self._ctx.figures
        since = await figures.last_maintenance() or await figures.installed_at()
        metrics.MAINTENANCE_AGE_SECONDS.set(_age(now, since))
