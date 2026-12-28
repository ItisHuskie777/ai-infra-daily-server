import asyncio
from collections.abc import AsyncGenerator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from datetime import timedelta

from app import logging
from app import redaction
from app import settings
from app.context import ImplementsSourceAdapter
from app.context import StageContext
from app.models import Model
from app.models import Source
from app.models import SourceHealth
from app.models import SourceItem
from app.repositories import SourceRun
from app.result import OnSuccess
from app.result import is_error
from app.sources import quarantine
from app.sources._common import FetchError
from app.sources.worker import BROWSER_KINDS

logger = logging.get_logger(__name__)


class FetchOutcome(Model):
    items: tuple[SourceItem, ...]
    health: tuple[SourceHealth, ...]


class _Settled(Model):
    items: tuple[SourceItem, ...] = ()
    error: str | None = None
    detail: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


class _Slots:
    """How many sources are read at a time, and how many of them with a browser."""

    __slots__ = ("_all", "_browsers")

    def __init__(self) -> None:
        self._all = asyncio.Semaphore(settings.SOURCE_FETCH_CONCURRENCY)
        self._browsers = asyncio.Semaphore(settings.BROWSER_CONCURRENCY)

    @asynccontextmanager
    async def taken_by(self, source: Source) -> AsyncGenerator[None]:
        if source.kind not in BROWSER_KINDS:
            async with self._all:
                yield

            return

        # NOTE: This one first, or waiting browsers would hold the places of the rest.
        async with self._browsers, self._all:
            yield


def _kept(items: Sequence[SourceItem], *, now: datetime) -> tuple[SourceItem, ...]:
    """The newest ones. Some feeds write the local time as if it were UTC, so an article
    can come from the future; it would stay the freshest news for hours."""

    dated = [
        item
        if item.published_at <= now
        else item.model_copy(update={"published_at": now})
        for item in items
    ]

    dated.sort(key=lambda item: item.published_at, reverse=True)

    return tuple(dated[: settings.MAX_ITEMS_PER_SOURCE])


def _age_note(items: Sequence[SourceItem], *, now: datetime) -> str | None:
    """What is odd about a source that answers and has published nothing for long."""

    newest = max((item.published_at for item in items), default=now)

    if now - newest <= timedelta(days=settings.SOURCE_STALE_DAYS):
        return None

    return f"newest item of {newest.date().isoformat()}"


def _settled(fetched: OnSuccess[list[SourceItem]], *, now: datetime) -> _Settled:
    if is_error(fetched):
        return _Settled(error=str(fetched))

    items = _kept(fetched, now=now)

    return _Settled(items=items, detail=_age_note(items, now=now))


async def _fetch_one(
    ctx: StageContext,
    source: Source,
    adapters: Mapping[str, ImplementsSourceAdapter],
    slots: _Slots,
) -> _Settled:
    adapter = adapters.get(source.kind)

    if adapter is None:
        return _Settled(error=str(FetchError.UNSUPPORTED), detail=source.kind)

    # NOTE: Each fetch is a task of its own, so the scope covers this source only.
    # The adapters below log URLs; the scope is what ties a line to its source.
    async with slots.taken_by(source):
        with logging.scoped(source_id=source.id):
            # NOTE: Adapter boundary; a vendor exception becomes a value so siblings
            # keep running (FR1.5).
            try:
                async with asyncio.timeout(settings.SOURCE_DEADLINE_SECONDS):
                    fetched = await adapter.fetch(ctx, source)

                # NOTE: Inside, since what an adapter returns can be as odd as what it
                # raises: a time without a zone cannot be compared with one that has it.
                return _settled(fetched, now=ctx.clock.now())
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                logger.warning(
                    "Source fetch hit its deadline.", extra={"source": source.id}
                )

                return _Settled(error=str(FetchError.FETCH_FAILED), detail="deadline")
            except Exception as cause:
                logger.exception("Source adapter raised.", extra={"source": source.id})

                # NOTE: The text of the exception is a library's, and is stored with
                # the source run. A browser names the cookie it could not set.
                return _Settled(
                    error=str(FetchError.FETCH_FAILED),
                    detail=redaction.redact(str(cause)),
                )


async def _store(
    ctx: StageContext, source: Source, settled: _Settled, started_at: datetime
) -> None:
    if settled.ok:
        logger.info(
            "Fetched source.",
            extra={"source": source.id, "count": len(settled.items)},
        )
    else:
        logger.error(
            "Source fetch failed.",
            extra={
                "source": source.id,
                "error": settled.error,
                "detail": settled.detail,
            },
        )

    if settled.ok and settled.detail is not None:
        logger.warning(
            "A source has published nothing for long.",
            extra={"source": source.id, "detail": settled.detail},
        )

    await ctx.items.insert_new(settled.items, first_seen_at=ctx.clock.now())

    await ctx.sources.record_run(
        SourceRun(
            source_id=source.id,
            started_at=started_at,
            finished_at=ctx.clock.now(),
            ok=settled.ok,
            error=settled.error,
            detail=settled.detail,
            item_count=len(settled.items),
        )
    )


async def _fetch_and_store(
    ctx: StageContext,
    source: Source,
    adapters: Mapping[str, ImplementsSourceAdapter],
    slots: _Slots,
    *,
    rests_since: datetime | None,
) -> _Settled:
    started_at = ctx.clock.now()

    settled = (
        await _fetch_one(ctx, source, adapters, slots)
        if rests_since is None
        else _Settled(
            error=str(FetchError.QUARANTINED),
            detail=f"since {rests_since.isoformat(timespec='seconds')}",
        )
    )

    await _store(ctx, source, settled, started_at)

    return settled


async def fetch_all(
    ctx: StageContext,
    sources: Sequence[Source],
    *,
    adapters: Mapping[str, ImplementsSourceAdapter],
) -> FetchOutcome:
    """Fetches every enabled source and stores what each gives as soon as it ends, so a
    run that is stopped keeps what it has. A failure is recorded and reported in source
    order, never propagated (FR1.5). A source that keeps breaking the limits of its
    process is left alone for some hours. Items are deduplicated by id across
    sources."""

    enabled = [source for source in sources if source.enabled]
    slots = _Slots()
    now = ctx.clock.now()

    reads = await ctx.sources.last_reads(
        not_asked=str(FetchError.QUARANTINED),
        since=now - timedelta(hours=settings.SOURCE_READS_HOURS),
    )

    resting = quarantine.resting(reads, now=now)

    settled = await asyncio.gather(
        *(
            _fetch_and_store(
                ctx, source, adapters, slots, rests_since=resting.get(source.id)
            )
            for source in enabled
        )
    )

    read = {
        source.id: result.error
        for source, result in zip(enabled, settled, strict=True)
        if source.id not in resting
    }

    if quarantine.is_our_fault(list(read.values())):
        logger.error(
            "Most sources broke their limits in one run; none of them rests for it.",
            extra={"read": len(read)},
        )

        await ctx.sources.forgive(read, now=ctx.clock.now())

    items = {
        item.id: item for result in reversed(settled) for item in reversed(result.items)
    }

    return FetchOutcome(
        items=tuple(reversed(items.values())),
        health=tuple(
            SourceHealth(
                source_id=source.id,
                name=source.name,
                ok=result.ok,
                error=result.error,
                item_count=len(result.items),
            )
            for source, result in zip(enabled, settled, strict=True)
        ),
    )
