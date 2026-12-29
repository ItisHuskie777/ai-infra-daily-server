from collections.abc import Collection
from collections.abc import Sequence
from collections.abc import Set
from datetime import datetime
from datetime import timedelta
from typing import NamedTuple

from app import logging
from app import settings
from app.content import close_pairs
from app.content import report_times
from app.content import turn_questions
from app.content.context import ContentContext
from app.models import Event
from app.models import StoredItem
from app.pipeline import _items
from app.pipeline import addresses
from app.pipeline import cluster
from app.pipeline.cluster import ClusterOutcome
from app.repositories.event_summaries import StoredSummary
from app.repositories.story_verdicts import StoryVerdict

logger = logging.get_logger(__name__)


class _Gain(NamedTuple):
    """What an event has gained since its readers were told of it, and the model was not
    asked about."""

    event: Event
    told: StoredSummary
    before: Sequence[StoredItem]
    # At addresses of their own, in the order this service saw them.
    reports: Sequence[StoredItem]
    # The reports, and what others say at their addresses.
    moving: Sequence[StoredItem]
    # Those that the model was asked about before, and called the same news.
    item_ids: frozenset[str]


def _gain_of(
    event: Event,
    items: Sequence[StoredItem],
    texts: Sequence[StoredSummary],
    verdict: StoryVerdict | None,
) -> _Gain | None:
    if len(texts) == 0:
        return None

    # The texts are in order, newest first.
    first_told_at = texts[-1].created_at
    judged_at = first_told_at if verdict is None else verdict.judged_at
    asked = frozenset[str]() if verdict is None else verdict.item_ids
    before = [i for i in items if i.first_seen_at <= first_told_at or i.id in asked]
    reports = _reports_after(before, items, event=event)

    if len(before) == 0 or len(reports) == 0:
        return None

    moved = {item.canonical_url for item in reports}

    return _Gain(
        event=event,
        told=next(text for text in texts if text.created_at <= judged_at),
        before=before,
        reports=reports,
        moving=[item for item in items if item.canonical_url in moved],
        item_ids=asked,
    )


def _reports_after(
    before: Sequence[StoredItem], items: Sequence[StoredItem], *, event: Event
) -> list[StoredItem]:
    """At addresses that were not known before. The report that names the event stays
    with it."""

    known = {item.canonical_url for item in before}

    return sorted(
        (
            item
            for item in items
            if item.kind in _items.REPORT_KINDS
            and item.canonical_url not in known
            and item.id != event.centroid_item_id
        ),
        key=lambda item: (item.first_seen_at, item.published_at, item.id),
    )


async def _gains(
    ctx: ContentContext, event_ids: Sequence[str], *, paper_sources: Set[str]
) -> list[_Gain]:
    events = await ctx.events.find_many(event_ids)
    items = await ctx.items.list_by_events(event_ids)
    texts = await ctx.summaries.list_for(event_ids)

    judged = {
        verdict.later_id: verdict
        for verdict in await ctx.verdicts.about(event_ids)
        if verdict.earlier_id == verdict.later_id
    }

    found = [
        _gain_of(
            events[id_],
            items.get(id_, ()),
            texts.get(id_, ()),
            judged.get(id_),
        )
        for id_ in event_ids
        if id_ in events
    ]

    gains = [
        gain
        for gain in found
        if gain is not None
        and report_times.is_worth_asking(
            addresses.coverage(gain.reports),
            close_pairs.reports_of(gain.reports),
            paper_sources=paper_sources,
        )
    ]

    gains.sort(key=lambda gain: (-len(addresses.coverage(gain.reports)), gain.event.id))

    return gains


def _late_part_of(gain: _Gain) -> _Gain:
    """The rule goes by the time, so what came before it stays with the old part."""

    since = report_times.turn_from(
        close_pairs.reports_of(gain.before), in_one_run=False
    )

    late = [item for item in gain.reports if item.first_seen_at >= since]
    moved = {item.canonical_url for item in late}

    return gain._replace(
        reports=late,
        moving=[item for item in gain.moving if item.canonical_url in moved],
    )


async def _first_of(ctx: ContentContext, gain: _Gain) -> StoredItem | None:
    """The report that names the new event, from the middle: the first and the last to
    come are more often about something else. One that has made an event before, and was
    moved to this one, cannot make another."""

    middle = len(gain.reports) // 2
    reports = [*gain.reports[middle:], *reversed(gain.reports[:middle])]
    ids = [cluster.event_id_for(item.id) for item in reports]
    taken = await ctx.events.find_many(ids)

    return next(
        (item for item, id_ in zip(reports, ids, strict=True) if id_ not in taken), None
    )


async def _split(
    ctx: ContentContext,
    gain: _Gain,
    *,
    asked: turn_questions.Question | None,
    at: datetime,
) -> str | None:
    """Gives the reports an event of their own, in the thread of the old one."""

    first = await _first_of(ctx, gain)

    if first is None:
        return None

    event_id = cluster.event_id_for(first.id)

    async with ctx.database.atomic():
        await ctx.events.create(
            Event(
                id=event_id,
                thread_id=gain.event.thread_id,
                title=first.title,
                created_at=at,
                updated_at=at,
                centroid_item_id=first.id,
            )
        )

        await ctx.items.assign_event([item.id for item in gain.moving], event_id)

        if asked is not None:
            await ctx.verdicts.save(
                [
                    turn_questions.verdict_on(
                        gain.event.id,
                        event_id,
                        is_new=True,
                        item_ids=asked.item_ids,
                        at=at,
                    )
                ]
            )

    return event_id


async def split_off(
    ctx: ContentContext,
    clustered: ClusterOutcome,
    *,
    withdrawn: Collection[str],
    paper_sources: Set[str],
) -> ClusterOutcome:
    """Clustering joins the reports of a new turn to the event of the story when they
    are near enough, and there nobody who had the story would learn of them. So an event
    that has gained reports since it was told is looked at, and a new turn becomes an
    event of its own. One that got no answer is looked at again in the next run."""

    gained = await ctx.events.gained_since(
        clustered.at - timedelta(hours=settings.EVENT_WINDOW_HOURS)
    )

    gains = await _gains(
        ctx,
        [event_id for event_id in gained if event_id not in withdrawn],
        paper_sources=paper_sources,
    )

    questions = [
        turn_questions.Question(
            turn_questions.known_from(gain.told),
            [item.title for item in shown],
            frozenset(item.id for item in shown),
        )
        for gain in gains
        for shown in [turn_questions.newest_of_each_source(gain.reports)]
    ]

    answers = await turn_questions.ask(ctx, questions)
    created: list[str] = []
    settled: list[StoryVerdict] = []

    for gain, question, answer in zip(gains, questions, answers, strict=True):
        is_new = answer

        if is_new is None:
            is_new = report_times.is_news_by_rule(
                close_pairs.reports_of(gain.before),
                close_pairs.reports_of(gain.reports),
                in_one_run=False,
            )

        if is_new:
            event_id = await _split(
                ctx,
                gain if answer is not None else _late_part_of(gain),
                asked=None if answer is None else question,
                at=clustered.at,
            )

            created.extend([] if event_id is None else [event_id])
        elif answer is not None:
            id_ = gain.event.id
            covered = gain.item_ids | question.item_ids

            settled.append(
                turn_questions.verdict_on(
                    id_, id_, is_new=False, item_ids=covered, at=clustered.at
                )
            )

    await ctx.verdicts.save(settled)

    logger.info(
        "Looked for new turns in events.",
        extra={"asked": len(gains), "split": len(created)},
    )

    return clustered.model_copy(update={"created": (*clustered.created, *created)})
