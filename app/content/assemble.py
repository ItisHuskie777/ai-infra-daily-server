from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime

import numpy

from app import settings
from app.content import editorial
from app.content import link_policy
from app.content import pool
from app.content import summaries
from app.edition_signals import EntrySignals
from app.models import DigestEventPlacement
from app.models import FeedbackSignal
from app.models import ItemKind
from app.models import Source
from app.models import StoredItem
from app.models import Thread
from app.pipeline import recommend
from app.pipeline import render
from app.pipeline.render import EntryContent
from app.pipeline.render import EntryTake
from app.repositories.editions import EditionEntry
from app.repositories.event_summaries import StoredSummary
from app.vectors import Vector

# Muting a source and the rest are on the preferences page; every link in the email is
# some 250 characters, and mail clients cut a long message off.
_FEEDBACK = (FeedbackSignal.MORE_LIKE_THIS, FeedbackSignal.LESS_LIKE_THIS)
_NEUTRAL_WEIGHT = 1.0


def _link_of(placement: DigestEventPlacement, summary: StoredSummary) -> str | None:
    """Where the headline points: to the page the text was written from. An item of a
    community has the address of its thread there."""

    urls = [summary.payload.url, *(i.url for i in _ordered_items(placement))]

    return next(
        (
            url
            for url in urls
            if url is not None
            and render.web_link(url) is not None
            and not link_policy.is_blocked(url)
        ),
        None,
    )


def _ordered_items(placement: DigestEventPlacement) -> list[StoredItem]:
    by_id = {item.id: item for item in placement.event.items}

    return [by_id[item_id] for item_id in placement.item_ids]


def _content(
    placement: DigestEventPlacement, summary: StoredSummary, thread: Thread | None
) -> EntryContent:
    return EntryContent(
        headline=summary.headline,
        summary=summary.summary,
        language=summary.language,
        url=_link_of(placement, summary),
        day_count=1 if thread is None else max(1, thread.day_count),
        takes=tuple(
            EntryTake(
                quote=take.quote,
                language=take.language,
                author=take.author,
                url=take.url,
                stance=take.stance,
            )
            for take in summary.payload.takes
            if settings.TAKES_ENABLED and not link_policy.is_blocked(take.url)
        ),
        feedback=_FEEDBACK,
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
        coverage_factor=recommend.coverage_boost(len(source_ids)),
        substance_factor=recommend.substance(sum(len(item.text) for item in items)),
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

        fragment = render.render_entry_fragment(
            _content(placement, summary, threads.get(event.thread_id or ""))
        )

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
                html_fragment=fragment.html,
                text_fragment=fragment.text,
                title_key=summary.title_key,
            )
        )

    entries.sort(key=lambda entry: (-entry.score, entry.event_id))

    return [
        entry.model_copy(update={"rank": rank})
        for rank, entry in enumerate(entries, start=1)
    ]


def similar_pairs(vectors: Mapping[str, Vector]) -> list[tuple[str, str]]:
    """The entries close enough to tell one story, each pair once in id order."""

    ids = sorted(vectors)

    if len(ids) < 2:
        return []

    matrix = numpy.stack([vectors[id_] for id_ in ids])
    close = matrix @ matrix.T >= settings.REDUNDANCY_SIMILARITY_THRESHOLD

    return [
        (ids[first], ids[second])
        for first, second in numpy.argwhere(numpy.triu(close, k=1))
    ]
