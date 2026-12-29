import asyncio
import time
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Sequence
from datetime import UTC
from datetime import timedelta
from typing import NamedTuple

from app import logging
from app import redaction
from app import settings
from app.content import assemble
from app.content import close_pairs
from app.content import editorial
from app.content import gate
from app.content import pool
from app.content import review
from app.content import source_policy
from app.content import summaries
from app.content import turns
from app.content import turns_inside
from app.content import withheld
from app.content.context import ContentContext
from app.content.gate import EditionQuality
from app.content.turns import Turns
from app.content_figures import ContentFigures
from app.content_figures import ContentOutcome
from app.content_figures import ContentStage
from app.lease_heartbeat import LeaseHeartbeat
from app.models import DigestEventPlacement
from app.models import Model
from app.models import Source
from app.models import SourceCategory
from app.pipeline import cluster
from app.pipeline import embed
from app.pipeline import link_policy
from app.pipeline import originals
from app.pipeline import rank
from app.pipeline import select
from app.pipeline import threads
from app.repositories import FencedLease
from app.repositories import leases
from app.repositories.editions import EditionDraft
from app.repositories.events import ToldEvent
from app.result import OnSuccess
from app.result import is_error
from app.sources import fetch_all

logger = logging.get_logger(__name__)

_LEASE = leases.CONTENT
_LEASE_DURATION = timedelta(seconds=90)


class ContentRunResult(Model):
    run_id: str
    figures: ContentFigures
    # None for a run that wrote no edition.
    edition_id: str | None = None


class _Assembled(Model):
    draft: EditionDraft
    quality: EditionQuality


class _Stories(NamedTuple):
    """What earlier editions told, and what continues it."""

    earlier: Sequence[ToldEvent]
    turns: Turns


class _Run:
    """One run and what is known of it so far."""

    __slots__ = (
        "_ctx",
        "_stage",
        "_started",
        "dry_run",
        "edition_id",
        "fallback_ratio",
        "heartbeat",
        "id",
        "keywords_not_admitted",
        "lease",
        "quality",
        "reasons",
        "reused",
        "sources_failed",
        "sources_read",
        "stage_seconds",
        "written",
    )

    def __init__(
        self,
        ctx: ContentContext,
        run_id: str,
        *,
        lease: FencedLease,
        heartbeat: LeaseHeartbeat,
        dry_run: bool,
    ) -> None:
        self._ctx = ctx
        self._stage: ContentStage | None = None
        self._started = 0.0
        self.id = run_id
        self.lease = lease
        self.heartbeat = heartbeat
        self.dry_run = dry_run
        self.edition_id: str | None = None
        self.reasons: tuple[str, ...] = ()
        self.stage_seconds: dict[str, float] = {}
        self.fallback_ratio = 0.0
        self.keywords_not_admitted = 0
        self.quality: EditionQuality | None = None
        self.reused = 0
        self.sources_failed = 0
        self.sources_read = 0
        self.written = 0

    def has_lost_lease(self) -> bool:
        return self.heartbeat.is_lost

    async def enter(self, stage: ContentStage) -> None:
        self.leave()
        await self._ctx.runs.set_stage(self.id, stage)

        self._ctx.llm.begin_stage(
            stage, seconds=settings.LLM_STAGE_DEADLINE_MINUTES * 60
        )

        self._stage = stage
        # NOTE: A duration needs a monotonic timer; the clock of the context is the wall
        # clock, and a test may hold it still.
        self._started = time.perf_counter()

    def leave(self) -> None:
        if self._stage is None:
            return

        seconds = round(time.perf_counter() - self._started, 3)
        self.stage_seconds[self._stage] = seconds

        logger.info(
            "Content stage finished.",
            extra={"stage": self._stage.value, "seconds": seconds},
        )

        self._stage = None

    def figures(self, outcome: ContentOutcome) -> ContentFigures:
        return ContentFigures(
            outcome=outcome,
            reasons=self.reasons,
            stage_seconds=self.stage_seconds,
            llm_calls=self._ctx.llm.calls,
            llm_tokens=self._ctx.llm.tokens,
            fallback_ratio=self.fallback_ratio,
            keywords_not_admitted=self.keywords_not_admitted,
            entries=0 if self.quality is None else self.quality.entries,
            summaries_written=self.written,
            summaries_reused=self.reused,
            summaries_failed=(
                0 if self.quality is None else self.quality.summaries_failed
            ),
            cookie_approval=(
                settings.COOKIE_SOURCES_APPROVED
                if source_policy.cookies_in_use()
                else None
            ),
        )


async def _fenced[T](
    ctx: ContentContext, lease: FencedLease, write: Callable[[], Awaitable[T]]
) -> OnSuccess[T]:
    """Does `write` as one unit, or nothing when the lease is another's by now."""

    async with ctx.database.atomic():
        held = await ctx.leases.fence(lease)

        if is_error(held):
            return held

        return await write()


async def _collect(ctx: ContentContext, run: _Run) -> None:
    await run.enter(ContentStage.SEED)
    await ctx.sources.seed(source_policy.default_sources(), now=ctx.clock.now())
    await run.enter(ContentStage.FETCH)

    fetched = await fetch_all.fetch_all(
        ctx, await ctx.sources.list_enabled(), adapters=ctx.adapters
    )

    run.sources_read = len(fetched.health)
    run.sources_failed = sum(not source.ok for source in fetched.health)
    await run.enter(ContentStage.EMBED)
    await embed.embed_pending_items(ctx)
    await run.enter(ContentStage.CLUSTER)

    clustered = await turns_inside.split_off(
        ctx,
        await cluster.cluster_recent_items(ctx),
        withdrawn=await ctx.withdrawals.event_ids(),
        paper_sources=_paper_sources(
            {source.id: source for source in await ctx.sources.list_all()}
        ),
    )

    await run.enter(ContentStage.THREADS)
    # NOTE: An edition has readers in every timezone, so its days are those of UTC.
    await threads.link_events(ctx, [*clustered.created, *clustered.updated], zone=UTC)
    # NOTE: The model for vectors takes some 3 GB and has no more work in this run.
    await ctx.embeddings.close()


async def _traced(
    ctx: ContentContext, placements: list[DigestEventPlacement]
) -> list[DigestEventPlacement]:
    """Entries that keep the text they have are not looked up again."""

    stored = await withheld.usable_texts(ctx, placements)

    def is_wanted(placement: DigestEventPlacement) -> bool:
        texts = stored.get(placement.event.id, ())

        return ctx.llm.refusal is None and summaries.usable(placement, texts) is None

    traced = await originals.attach(ctx, placements, is_wanted=is_wanted)

    return [
        select.reordered(allowed)
        for entry in await withheld.without_held_back(ctx, placements, traced)
        if (allowed := link_policy.allowed_entry(entry)) is not None
    ]


async def _texts(
    ctx: ContentContext, run: _Run, placements: list[DigestEventPlacement]
) -> dict[str, summaries.StoredSummary]:
    stored = await withheld.usable_texts(ctx, placements)
    reused, missing = summaries.split_by_need(placements, stored)
    written = await summaries.write_missing(ctx, missing)
    run.reused = len(reused)
    run.written = len(written)

    return {**reused, **written}


async def _stories(
    ctx: ContentContext,
    placements: Sequence[DigestEventPlacement],
    sources: dict[str, Source],
) -> _Stories:
    earlier = await ctx.events.told_since(
        ctx.clock.now() - timedelta(days=settings.REPEAT_LOOKBACK_DAYS)
    )

    return _Stories(
        earlier,
        await turns.judge(
            ctx, placements, earlier, paper_sources=_paper_sources(sources)
        ),
    )


def _paper_sources(sources: dict[str, Source]) -> set[str]:
    return {
        source.id
        for source in sources.values()
        if source.category is SourceCategory.PAPER
    }


async def _assembled(
    ctx: ContentContext,
    run: _Run,
    placements: list[DigestEventPlacement],
    texts: dict[str, summaries.StoredSummary],
    *,
    scored: dict[str, editorial.ScoredEvent],
    sources: dict[str, Source],
    stories: _Stories,
) -> _Assembled:
    entries = assemble.create_entries(
        placements,
        texts,
        relevance={event_id: entry.relevance for event_id, entry in scored.items()},
        sources=sources,
        threads=await rank.load_threads(ctx, [entry.event for entry in placements]),
        now=ctx.clock.now(),
    )

    vectors = await rank.centroid_vectors(
        ctx, [entry.event for entry in placements if entry.event.id in texts]
    )

    sections = {
        section: sum(entry.section is section for entry in entries)
        for section in dict.fromkeys(entry.section for entry in entries)
    }

    quality = EditionQuality(
        entries=len(entries),
        sections=len(sections),
        summaries_failed=len(placements) - len(entries),
        heuristic=sum(scored[entry.event.id].is_heuristic for entry in placements),
        items=sum(len(entry.event.items) for entry in scored.values()),
        sources_read=run.sources_read,
        sources_failed=run.sources_failed,
    )

    pairs = await asyncio.to_thread(
        assemble.pairs_of,
        close_pairs.told_by(
            [entry for entry in placements if entry.event.id in texts], vectors
        ),
        stories.earlier,
        turns=stories.turns,
        paper_sources=_paper_sources(sources),
    )

    return _Assembled(
        draft=EditionDraft(
            id=ctx.ids.new(),
            run_id=run.id,
            entries=tuple(entries),
            pairs=tuple(pairs),
            stats={"sections": sections, **quality.model_dump()},
        ),
        quality=quality,
    )


async def _make_edition(ctx: ContentContext, run: _Run) -> _Assembled | ContentOutcome:
    await _collect(ctx, run)

    if run.has_lost_lease():
        return ContentOutcome.LEASE_LOST

    await run.enter(ContentStage.SCORE)
    sources = {source.id: source for source in await ctx.sources.list_all()}

    window = await editorial.score_window(
        ctx, sources, withdrawn=await ctx.withdrawals.event_ids()
    )

    await run.enter(ContentStage.POOL)

    chosen = pool.build(
        [entry.event for entry in window],
        await ctx.keywords.most_common(limit=settings.POOL_KEYWORDS_MAX),
    )

    run.keywords_not_admitted = chosen.keywords_not_admitted
    await run.enter(ContentStage.REVIEW)
    # NOTE: The one question about the whole pool comes before the many about turns.
    # After some failures in a row the rest of the stage goes without the model.
    groups = await review.find_same_story(ctx, chosen.entries)
    stories = await _stories(ctx, chosen.entries, sources)
    merged = await review.merge_same_story(ctx, chosen.entries, groups, stories.turns)
    await run.enter(ContentStage.ORIGINALS)
    placements = await _traced(ctx, [select.reordered(entry) for entry in merged])

    if run.has_lost_lease():
        return ContentOutcome.LEASE_LOST

    await run.enter(ContentStage.SUMMARISE)
    texts = await _texts(ctx, run, placements)
    await run.enter(ContentStage.ASSEMBLE)

    return await _assembled(
        ctx,
        run,
        placements,
        texts,
        scored={entry.event.id: entry for entry in window},
        sources=sources,
        stories=stories._replace(turns=stories.turns.after_merging(merged)),
    )


async def _publish(ctx: ContentContext, run: _Run, made: _Assembled) -> ContentOutcome:
    run.quality = made.quality
    run.fallback_ratio = round(made.quality.fallback_ratio, 4)
    edition_id = made.draft.id

    if not run.dry_run:
        saved = await _fenced(
            ctx, run.lease, lambda: ctx.editions.save_draft(made.draft)
        )

        if is_error(saved):
            return ContentOutcome.LEASE_LOST

        run.edition_id = edition_id

    await run.enter(ContentStage.GATE)

    recent = await ctx.editions.sizes_since(
        ctx.clock.now() - timedelta(hours=gate.MEDIAN_WINDOW_HOURS)
    )

    run.reasons = gate.refusals(made.quality, recent=recent)

    if not run.reasons and gate.is_far_below(made.quality, recent):
        logger.warning(
            "The edition is small because there was little news.",
            extra={"entries": made.quality.entries, "items": made.quality.items},
        )

    if run.dry_run:
        return ContentOutcome.DRY_RUN

    if run.reasons:
        refused = await _fenced(ctx, run.lease, lambda: ctx.editions.refuse(edition_id))

        return ContentOutcome.LEASE_LOST if is_error(refused) else ContentOutcome.GATED

    await run.enter(ContentStage.PUBLISH)
    hold = timedelta(minutes=settings.CANARY_HOLD_MINUTES)

    published = await _fenced(
        ctx, run.lease, lambda: ctx.editions.publish(edition_id, hold=hold)
    )

    if is_error(published):
        return ContentOutcome.LEASE_LOST

    return ContentOutcome.PUBLISHED if published else ContentOutcome.PAUSED


async def _work(
    ctx: ContentContext, run: _Run, deadline: asyncio.Timeout
) -> ContentOutcome:
    try:
        async with deadline:
            made = await _make_edition(ctx, run)
    except TimeoutError:
        if not deadline.expired():
            raise

        return ContentOutcome.DEADLINE

    if isinstance(made, ContentOutcome):
        return made

    # NOTE: Outside the deadline. All that cost time is done, and an edition is not
    # thrown away in its last second.
    return await _publish(ctx, run, made)


async def _finish(
    ctx: ContentContext, run: _Run, outcome: ContentOutcome
) -> ContentRunResult:
    run.leave()
    await ctx.llm.store_usage()
    figures = run.figures(outcome)
    await ctx.runs.finish(run.id, figures, edition_id=run.edition_id)

    return ContentRunResult(run_id=run.id, figures=figures, edition_id=run.edition_id)


async def _hold_lease(
    ctx: ContentContext, run: _Run, deadline: asyncio.Timeout
) -> ContentRunResult:
    async def begin() -> None:
        await ctx.runs.abandon_unfinished()
        await ctx.editions.delete_drafts()
        await ctx.runs.start(run.id)

    if is_error(await _fenced(ctx, run.lease, begin)):
        return ContentRunResult(
            run_id=run.id, figures=run.figures(ContentOutcome.LEASE_LOST)
        )

    try:
        outcome = await _work(ctx, run, deadline)
    except asyncio.CancelledError:
        await _finish(ctx, run, ContentOutcome.CANCELLED)
        logger.warning("The content run was cancelled.")

        raise
    except Exception as error:
        logger.exception("The content run crashed.")
        run.reasons = (redaction.redact(repr(error)),)
        outcome = ContentOutcome.CRASHED

    return await _finish(ctx, run, outcome)


def _log_end(result: ContentRunResult) -> None:
    figures = result.figures

    if figures.outcome in {
        ContentOutcome.PUBLISHED,
        ContentOutcome.PAUSED,
        ContentOutcome.DRY_RUN,
        ContentOutcome.LEASE_HELD,
    }:
        logger.info(
            "The content run finished.",
            extra={
                "outcome": figures.outcome.value,
                "edition_id": result.edition_id,
                "entries": figures.entries,
            },
        )
    else:
        logger.error(
            "The content run published nothing.",
            extra={"outcome": figures.outcome.value, "reasons": figures.reasons},
        )


async def run_content(
    ctx: ContentContext, *, dry_run: bool, deadline: asyncio.Timeout | None = None
) -> ContentRunResult:
    """Collects the news, writes what is missing and publishes one edition. Runs do not
    overlap: the second of two ends at once with `LEASE_HELD`. Whatever stops a run,
    the scores and texts it has paid for are stored and the next run goes on from them.
    `deadline` replaces the one of the settings."""

    run_id = ctx.ids.new()

    with logging.scoped(run_id=run_id):
        lease = await ctx.leases.acquire(
            _LEASE, holder=run_id, duration=_LEASE_DURATION
        )

        if is_error(lease):
            figures = ContentFigures(outcome=ContentOutcome.LEASE_HELD)
            await ctx.runs.record_skipped(run_id, figures)
            result = ContentRunResult(run_id=run_id, figures=figures)
            _log_end(result)

            return result

        if deadline is None:
            deadline = asyncio.timeout(settings.CONTENT_RUN_DEADLINE_MINUTES * 60)

        if source_policy.cookies_in_use():
            logger.info(
                "Sources are read with the cookie of a person.",
                extra={"approval": settings.COOKIE_SOURCES_APPROVED},
            )

        try:
            async with LeaseHeartbeat(
                lease, connect=ctx.connect, duration=_LEASE_DURATION
            ) as heartbeat:
                run = _Run(
                    ctx, run_id, lease=lease, heartbeat=heartbeat, dry_run=dry_run
                )

                result = await _hold_lease(ctx, run, deadline)
        finally:
            await ctx.leases.release(lease)

        _log_end(result)

        return result
