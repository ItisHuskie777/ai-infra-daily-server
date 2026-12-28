from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Set
from datetime import datetime
from datetime import timedelta

import numpy

from app import settings
from app.content import editorial
from app.content import pool
from app.content import summaries
from app.edition_signals import EntrySignals
from app.models import DigestEventPlacement
from app.models import EntryView
from app.models import ItemKind
from app.models import Source
from app.models import StoredItem
from app.models import TakeView
from app.models import Thread
from app.pipeline import _items
from app.pipeline import addresses
from app.pipeline import link_policy
from app.pipeline import recommend
from app.pipeline import render
from app.pipeline.render import WebLink
from app.repositories.editions import EditionEntry
from app.repositories.editions import EditionPair
from app.repositories.event_summaries import StoredSummary
from app.repositories.events import ToldEvent
from app.vectors import Vector

_NEUTRAL_WEIGHT = 1.0
_PAPERS = "\x00papers"


def _link_of(placement: DigestEventPlacement, summary: StoredSummary) -> WebLink | None:
    """Where the headline points: to the page the text was written from. An item of a
    community has the address of its thread there."""

    urls = [summary.payload.url, *(i.url for i in _ordered_items(placement))]

    return next(
        (
            link
            for url in urls
            if url is not None
            and (link := render.web_link(url)) is not None
            and not link_policy.is_blocked(url)
        ),
        None,
    )


def _ordered_items(placement: DigestEventPlacement) -> list[StoredItem]:
    by_id = {item.id: item for item in placement.event.items}

    return [by_id[item_id] for item_id in placement.item_ids]


def _view(
    placement: DigestEventPlacement, summary: StoredSummary, thread: Thread | None
) -> EntryView:
    link = _link_of(placement, summary)

    return EntryView(
        title=summary.headline,
        summary=summary.summary,
        language=summary.language,
        url=None if link is None else link.url,
        domain=None if link is None else link.domain,
        day_number=1 if thread is None else max(1, thread.day_count),
        takes=tuple(
            TakeView(
                quote=take.quote,
                language=take.language,
                author=take.author,
                url=take.url,
                stance=take.stance,
            )
            for take in summary.payload.takes
            if settings.TAKES_ENABLED and not link_policy.is_blocked(take.url)
        ),
    )


def _signals(
    placement: DigestEventPlacement,
    summary: StoredSummary,
    *,
    relevance: float,
    sources: Mapping[str, Source],
) -> EntrySignals:
    items = _ordered_items(placement)
    source_ids = dict.fromkeys(item.source_id for item in items)

    return EntrySignals(
        relevance=relevance,
        source_weights={
            id_: sources[id_].weight if id_ in sources else _NEUTRAL_WEIGHT
            for id_ in source_ids
        },
        coverage_factor=recommend.coverage_boost(len(addresses.coverage(items))),
        substance_factor=recommend.substance(
            sum(len(item.text) for item in items),
            has_primary=recommend.has_primary(items),
        ),
        published_at=max(item.published_at for item in items),
        item_kinds={item.id: item.kind for item in items},
        keywords_text=pool.keywords_text(
            summary.headline, placement.event, placement.event.topics
        ),
        individual_voice=any(item.kind is ItemKind.COMMENTARY for item in items),
        lead_source_id=items[0].source_id,
    )


def create_entries(
    placements: Sequence[DigestEventPlacement],
    texts: Mapping[str, StoredSummary],
    *,
    relevance: Mapping[str, float],
    sources: dict[str, Source],
    threads: Mapping[str, Thread],
    now: datetime,
) -> list[EditionEntry]:
    """One entry for every placement that has a text, best first. The score is taken
    again, since an entry may have gained the items of another."""

    entries: list[EditionEntry] = []

    for placement in placements:
        event = placement.event
        summary = texts.get(event.id)

        if summary is None:
            continue

        entries.append(
            EditionEntry(
                event_id=event.id,
                signature=summaries.signature_of(placement.item_ids),
                summary_signature=summary.signature,
                section=placement.section,
                rank=0,
                score=editorial.editorial_score(
                    event,
                    relevance=relevance[event.id],
                    topics=event.topics,
                    sources=sources,
                    now=now,
                ),
                topics=event.topics,
                item_ids=placement.item_ids,
                signals=_signals(
                    placement,
                    summary,
                    relevance=relevance[event.id],
                    sources=sources,
                ),
                view=_view(placement, summary, threads.get(event.thread_id or "")),
                title_key=summary.title_key,
            )
        )

    entries.sort(key=lambda entry: (-entry.score, entry.event_id))

    return [
        entry.model_copy(update={"rank": rank})
        for rank, entry in enumerate(entries, start=1)
    ]


def told_by(
    placements: Sequence[DigestEventPlacement], vectors: Mapping[str, Vector]
) -> list[ToldEvent]:
    """The entries of this edition as those of earlier ones are read from the store."""

    told: list[ToldEvent] = []

    for placement in placements:
        vector = vectors.get(placement.event.id)

        if vector is None:
            continue

        items = _ordered_items(placement)
        reports = [i for i in items if i.kind in _items.REPORT_KINDS] or items
        times = [item.published_at for item in reports]

        told.append(
            ToldEvent(
                event_id=placement.event.id,
                vector=vector,
                source_ids=addresses.coverage(items),
                first_report_at=min(times),
                last_report_at=max(times),
            )
        )

    return told


def _is_follow_up(first: ToldEvent, second: ToldEvent) -> bool:
    """Whether the later of the two is news to those who had the earlier one. Vectors
    cannot tell a late report from a new turn of the story, but a new turn is reported
    by many at once and after the reports of the first have ended."""

    earlier, later = sorted((first, second), key=lambda event: event.first_report_at)
    quiet = timedelta(hours=settings.FOLLOW_UP_AFTER_HOURS)

    return (
        len(later.source_ids) >= settings.FOLLOW_UP_MIN_SOURCES
        and later.first_report_at >= earlier.last_report_at + quiet
    )


def _origin(event: ToldEvent, paper_sources: Set[str]) -> str | None:
    """The one source of the event, all paper feeds being one, or None."""

    origins = {
        _PAPERS if source_id in paper_sources else source_id
        for source_id in event.source_ids
    }

    return origins.pop() if len(origins) == 1 else None


def pairs_of(
    current: Sequence[ToldEvent],
    earlier: Sequence[ToldEvent],
    *,
    paper_sources: Set[str],
) -> list[EditionPair]:
    """The entries close enough to stand for each other, each pair once in id order,
    and with them the events of earlier editions whose story an entry repeats. Two
    papers, or two posts of one source, are alike in their manner; they have to be
    closer than that to be one story."""

    if len(current) == 0:
        return []

    own = {event.event_id for event in current}
    others = [*current, *(event for event in earlier if event.event_id not in own)]

    close = (
        numpy.stack([event.vector for event in current])
        @ numpy.stack([event.vector for event in others]).T
    )

    origins = [_origin(event, paper_sources) for event in others]
    pairs: list[EditionPair] = []

    for row, column in numpy.argwhere(
        close >= settings.REDUNDANCY_SIMILARITY_THRESHOLD
    ):
        # An entry meets each other entry twice, and itself once.
        if column <= row:
            continue

        first, second = current[row], others[column]
        has_one_origin = origins[row] is not None and origins[row] == origins[column]

        is_repeat = (
            not has_one_origin
            or close[row, column] >= settings.SAME_ORIGIN_SIMILARITY_THRESHOLD
        ) and not _is_follow_up(first, second)

        if is_repeat or column < len(current):
            event_a, event_b = sorted((first.event_id, second.event_id))
            pairs.append(EditionPair(event_a, event_b, is_repeat))

    return sorted(pairs)
