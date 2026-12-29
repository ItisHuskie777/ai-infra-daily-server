import asyncio
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from app import logging
from app import settings
from app.adapters import browser
from app.adapters import child
from app.adapters import clock
from app.adapters import http
from app.adapters.browser import ImplementsBrowser
from app.adapters.child import Limits
from app.adapters.clock import ImplementsClock
from app.adapters.http import ImplementsHttp
from app.models import Comment
from app.models import Model
from app.models import Source
from app.models import SourceItem
from app.models import SourceKind
from app.result import is_error
from app.sources import pages
from app.sources import registry
from app.sources._common import FetchError
from app.sources.page import json_size

logger = logging.get_logger(__name__)

BROWSER_KINDS: frozenset[SourceKind] = frozenset({"x", "xiaohongshu"})


class Request(Model):
    source: Source
    # Canonical addresses of items the service already has from this source.
    known: frozenset[str]
    log_scope: dict[str, str]


class Answer(Model):
    items: tuple[SourceItem, ...] = ()
    error: FetchError | None = None


@dataclass(frozen=True, slots=True)
class _Context:
    http: ImplementsHttp
    browser: ImplementsBrowser | None
    clock: ImplementsClock


def limits_for(kind: SourceKind) -> Limits:
    if kind in BROWSER_KINDS:
        return Limits(
            memory_bytes=settings.BROWSER_PROCESS_MEMORY_BYTES,
            cpu_seconds=settings.BROWSER_PROCESS_CPU_SECONDS,
        )

    return Limits(
        memory_bytes=settings.SOURCE_PROCESS_MEMORY_BYTES,
        cpu_seconds=settings.SOURCE_PROCESS_CPU_SECONDS,
    )


def newest(items: list[SourceItem]) -> list[SourceItem]:
    ordered = sorted(items, key=lambda item: item.published_at, reverse=True)

    return ordered[: settings.MAX_ITEMS_PER_SOURCE]


def _within_its_share(item: SourceItem) -> SourceItem | None:
    """With as many of its comments, the best first, as there is room for."""

    room = settings.SOURCE_ITEM_BYTES - json_size(
        item.model_copy(update={"comments": ()})
    )

    if room < 0:
        logger.warning(
            "Left out an item that is too large.", extra={"source": item.source_id}
        )

        return None

    kept: list[Comment] = []

    for comment in item.comments:
        # With the comma behind it.
        room -= json_size(comment) + 1

        if room < 0:
            break

        kept.append(comment)

    return item.model_copy(update={"comments": tuple(kept)})


def fitting(items: Sequence[SourceItem]) -> list[SourceItem]:
    """All as they are when the answer can hold them, and else each cut to its share: a
    few long discussions must not cost the source its news."""

    frame = json_size(Answer()) + len(items)

    if frame + sum(map(json_size, items)) <= settings.SOURCE_PROCESS_OUTPUT_BYTES:
        return list(items)

    return [kept for item in items if (kept := _within_its_share(item)) is not None]


async def _answer(request: Request) -> Answer:
    source = request.source
    client = http.create(user_agent=settings.USER_AGENT, post_origins=())

    ctx = _Context(
        http=client,
        browser=browser.default() if source.kind in BROWSER_KINDS else None,
        clock=clock.default(),
    )

    adapter = registry.create_adapters(client, known=request.known)[source.kind]

    try:
        fetched = await adapter.fetch(ctx, source)

        if isinstance(fetched, FetchError):
            return Answer(error=fetched)

        if is_error(fetched):
            return Answer(error=FetchError.FETCH_FAILED)

        items = await pages.with_page_text(
            client, source, newest(fetched), known=request.known
        )
    finally:
        if ctx.browser is not None:
            await ctx.browser.close()

        await client.close()

    return Answer(items=tuple(fitting(items)))


def _answer_or_reason(request: Request) -> Answer:
    # NOTE: The boundary of the process. The text of the exception goes to the log,
    # which takes secrets out, and what is stored is the name of the error.
    try:
        return asyncio.run(_answer(request))
    except MemoryError:
        child.exit_out_of_memory()
    except Exception:
        logger.exception(
            "The process of a source raised.", extra={"source": request.source.id}
        )

    return Answer(error=FetchError.ADAPTER_RAISED)


def main() -> None:
    """Reads one source: a `Request` comes in at the standard input, an `Answer` goes
    out at the standard output."""

    request = Request.model_validate_json(sys.stdin.buffer.read())
    child.confine(limits_for(request.source.kind))
    logging.configure(level=settings.LOG_LEVEL)

    with logging.scoped(**request.log_scope):
        answer = _answer_or_reason(request)

    sys.stdout.buffer.write(answer.model_dump_json().encode())


if __name__ == "__main__":
    main()
