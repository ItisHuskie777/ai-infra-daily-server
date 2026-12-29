import asyncio
import hashlib
from collections.abc import Mapping
from collections.abc import Sequence

from app import logging
from app import settings
from app.content.context import ContentContext
from app.models import DigestEventPlacement
from app.models import EventWithItems
from app.models import ItemKind
from app.models import StoredItem
from app.pipeline import _items
from app.pipeline import render
from app.pipeline import select
from app.pipeline import summarise
from app.pipeline.clean_text import clean_text
from app.pipeline.summarise import EventSummary
from app.repositories.event_summaries import StoredSummary
from app.repositories.event_summaries import SummaryPayload
from app.repositories.event_summaries import SummaryTake
from app.result import is_error
from app.sources import normalise

logger = logging.get_logger(__name__)

_SIGNATURE_LENGTH = 24
_MAX_TAKES = 2


def signature_of(item_ids: Sequence[str]) -> str:
    """The same for the same items in any order."""

    material = "\n".join(sorted(set(item_ids)))

    return hashlib.sha256(material.encode()).hexdigest()[:_SIGNATURE_LENGTH]


def _is_from_others(
    known: set[str], fresh: Sequence[StoredItem], event: EventWithItems
) -> bool:
    """Whether the text tells what others said of an address whose publisher is among
    the new items. The others are out of the event by now, or beside it as a
    discussion."""

    told_of = {item.canonical_url for item in event.items if item.id in known}
    left_out = known - {item.id for item in event.items}

    return any(
        item.kind is not ItemKind.DISCUSSION
        and (len(left_out) > 0 or item.canonical_url in told_of)
        for item in fresh
    )


def _tells(
    summary: StoredSummary, items: Sequence[StoredItem], event: EventWithItems
) -> bool:
    """Whether the text still covers the entry: nothing of weight came after it."""

    known = set(summary.item_ids)
    fresh = [item for item in items if item.id not in known]

    if _is_from_others(known, fresh, event):
        return False

    return len(fresh) < settings.FOLLOW_UP_MIN_NEW_ITEMS and not any(
        item.kind in _items.REPORT_KINDS for item in fresh
    )


def usable(
    placement: DigestEventPlacement, stored: Sequence[StoredSummary]
) -> StoredSummary | None:
    """The text the entry can keep, or None when it needs a new one. `stored` are the
    texts of its event, newest first."""

    signature = signature_of(placement.item_ids)
    exact = next((text for text in stored if text.signature == signature), None)

    if exact is not None:
        return exact

    items = _items.chosen_items(placement)

    return next((text for text in stored if _tells(text, items, placement.event)), None)


def _takes_of(summary: EventSummary) -> tuple[SummaryTake, ...]:
    """A quotation is shown word for word or not at all, so one that holds an address
    is left out instead of being cleaned."""

    return tuple(
        SummaryTake(
            quote=take.quote,
            language=normalise.detect_language(take.quote),
            author=clean_text(take.author or ""),
            url=take.url,
            stance=clean_text(take.stance),
        )
        for take in summary.takes
        if clean_text(take.quote) == render.clean_line(take.quote)
    )


async def _write(
    ctx: ContentContext, placement: DigestEventPlacement
) -> StoredSummary | None:
    if await ctx.llm.refuse() is not None:
        return None

    written = await summarise.summarise_event(
        ctx,
        placement,
        max_takes=_MAX_TAKES if settings.TAKES_ENABLED else 0,
    )

    if is_error(written):
        return None

    headline = clean_text(written.title)
    text = clean_text(written.summary)

    if headline == "" or text == "":
        logger.warning(
            "A summary held nothing but addresses.",
            extra={"event_id": placement.event.id},
        )

        return None

    items = {item.id: item for item in placement.event.items}
    chosen = [items[item_id] for item_id in placement.item_ids]

    summary = StoredSummary(
        event_id=placement.event.id,
        signature=signature_of(placement.item_ids),
        headline=headline,
        summary=text,
        language=written.language,
        payload=SummaryPayload(
            url=next(
                (item.url for item in chosen if render.web_link(item.url) is not None),
                None,
            ),
            takes=_takes_of(written),
        ),
        item_ids=placement.item_ids,
        item_kinds={item.id: item.kind for item in chosen},
        topics=placement.event.topics,
        title_key=select.title_key(chosen[0].title),
        created_at=ctx.clock.now(),
    )

    # NOTE: Stored before the next one is asked for, so a run that is stopped loses no
    # text that was paid for.
    await ctx.summaries.save(summary)

    return summary


async def write_missing(
    ctx: ContentContext, placements: Sequence[DigestEventPlacement]
) -> dict[str, StoredSummary]:
    """By event. An entry whose summary failed, or was not reached, is left out."""

    semaphore = asyncio.Semaphore(settings.SUMMARY_CONCURRENCY)

    async def written(placement: DigestEventPlacement) -> StoredSummary | None:
        async with semaphore:
            return await _write(ctx, placement)

    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(written(placement)) for placement in placements]

    return {
        summary.event_id: summary
        for task in tasks
        if (summary := task.result()) is not None
    }


def split_by_need(
    placements: Sequence[DigestEventPlacement],
    stored: Mapping[str, Sequence[StoredSummary]],
) -> tuple[dict[str, StoredSummary], list[DigestEventPlacement]]:
    """The texts that can be used again, by event, and the entries that need one."""

    reused: dict[str, StoredSummary] = {}
    missing: list[DigestEventPlacement] = []

    for placement in placements:
        found = usable(placement, stored.get(placement.event.id, ()))

        if found is None:
            missing.append(placement)
        else:
            reused[placement.event.id] = found

    return reused, missing
