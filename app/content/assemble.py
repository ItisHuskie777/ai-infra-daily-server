from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Set
from datetime import datetime

from app import settings
from app.content import close_pairs
from app.content import editorial
from app.content import pool
from app.content import summaries
from app.content.turns import Turns
from app.edition_signals import EntrySignals
from app.models import DigestEventPlacement
from app.models import EntryView
from app.models import ItemKind
from app.models import PairRelation
from app.models import Source
from app.models import StoredItem
from app.models import TakeView
from app.models import Thread
from app.pipeline import addresses
from app.pipeline import link_policy
from app.pipeline import recommend
from app.pipeline import render
from app.pipeline.render import WebLink
from app.repositories.editions import EditionEntry
from app.repositories.editions import EditionPair
from app.repositories.event_summaries import StoredSummary
from app.repositories.events import ToldEvent
from app.sources import identity

_NEUTRAL_WEIGHT = 1.0


def _link_of(
    placement: DigestEventPlacement,
    summary: StoredSummary,
    sources: Mapping[str, Source],
) -> WebLink | None:
    """Where the headline points: to the page the text was written from. An item of a
    community has the address of its thread there. Who only names an address of another
    source does not speak for it, so the reader is led to the one who says it."""

    items = _ordered_items(placement)
    borrowed = [item for item in items if addresses.is_borrowed(item, sources)]
    spoken_for = {item.url for item in items if item not in borrowed}
    not_theirs = {item.url for item in borrowed} - spoken_for

    urls = [
        *(
            url
            for url in (summary.payload.url, *(item.url for item in items))
            if url not in not_theirs
        ),
        *(
            identity.home_of(sources[item.source_id])
            for item in borrowed
            if item.source_id in sources
        ),
    ]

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
    placement: DigestEventPlacement,
    summary: StoredSummary,
    thread: Thread | None,
    sources: Mapping[str, Source],
) -> EntryView:
    link = _link_of(placement, summary, sources)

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
                view=_view(
                    placement, summary, threads.get(event.thread_id or ""), sources
                ),
                title_key=summary.title_key,
            )
        )

    entries.sort(key=lambda entry: (-entry.score, entry.event_id))

    return [
        entry.model_copy(update={"rank": rank})
        for rank, entry in enumerate(entries, start=1)
    ]


def pairs_of(
    current: Sequence[ToldEvent],
    earlier: Sequence[ToldEvent],
    *,
    turns: Turns,
    paper_sources: Set[str],
) -> list[EditionPair]:
    """What the choice for a reader has to know of the entries that are alike, and with
    them of the events of earlier editions."""

    pairs: list[EditionPair] = []

    for pair in close_pairs.find(current, earlier, paper_sources=paper_sources):
        first, second = sorted((pair.earlier.event_id, pair.later.event_id))
        order = turns.order_of(first, second)

        if order is not None:
            pairs.append(EditionPair(*order, PairRelation.CONTINUED))
        elif pair.is_alike:
            pairs.append(EditionPair(first, second, PairRelation.REPEAT))
        elif pair.earlier_is_current and pair.later_is_current:
            pairs.append(EditionPair(first, second, PairRelation.SIMILAR))

    return sorted(pairs)
