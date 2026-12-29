import asyncio
from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Set
from datetime import datetime
from datetime import timedelta
from typing import NamedTuple

from pydantic import BaseModel
from pydantic import Field

from app import logging
from app import settings
from app.content import close_pairs
from app.content import report_times
from app.content.context import ContentContext
from app.models import DigestEventPlacement
from app.models import Event
from app.models import StoredItem
from app.pipeline import _items
from app.pipeline import _untrusted
from app.pipeline import addresses
from app.pipeline import cluster
from app.pipeline import rank
from app.pipeline.cluster import ClusterOutcome
from app.repositories.event_summaries import StoredSummary
from app.repositories.events import ToldEvent
from app.repositories.story_verdicts import StoryVerdict
from app.result import is_error

logger = logging.get_logger(__name__)

# One title of a feed for each source, and so much of each.
_TITLES = 12
_TITLE_CHARACTERS = 160
_SYSTEM_PROMPT = (
    "You are the editor of a daily AI-news email. Your readers have read the earlier "
    "part of a story, and you decide whether later reports tell them something new. "
    + _untrusted.RULE
)


class _Answer(BaseModel):
    pair: int
    is_new_development: bool


class _Turns(BaseModel):
    answers: list[_Answer] = Field(default_factory=list)


class _Question(NamedTuple):
    earlier: Sequence[str]
    later: Sequence[str]
    # The reports that the later titles are of.
    item_ids: frozenset[str]


class Turns(NamedTuple):
    """Pairs of events that are alike, the earlier one first, of which the later one is
    news to those who had the earlier one. Any other that is alike is a repetition."""

    # By when this service saw the later one.
    news: tuple[tuple[str, str], ...]

    def order_of(self, first: str, second: str) -> tuple[str, str] | None:
        """The two in their order, or None when neither is news after the other."""

        return next(
            (pair for pair in ((first, second), (second, first)) if pair in self.news),
            None,
        )

    def after_merging(self, entries: Sequence[DigestEventPlacement]) -> Turns:
        """What was said of an event holds for the entry it was merged into. When the
        members differ, the entry is news: to tell a story twice does less harm than to
        keep a turn from everybody."""

        entry_of = {
            item.event_id: entry.event.id
            for entry in entries
            for item in entry.event.items
            if item.event_id is not None
        }

        # An entry can hold a part from before an event and one from after it. The last
        # one counts.
        found: dict[frozenset[str], tuple[str, str]] = {}

        for earlier, later in self.news:
            pair = entry_of.get(earlier, earlier), entry_of.get(later, later)
            found.pop(frozenset(pair), None)

            if pair[0] != pair[1]:
                found[frozenset(pair)] = pair

        return Turns(tuple(found.values()))


NOTHING_JUDGED = Turns(())


def _newest_of_each_source(reports: Sequence[StoredItem]) -> list[StoredItem]:
    """The newest first, by when this service saw them. One title for each source: what
    many posts of one say must not push out what the others say."""

    found: dict[str, StoredItem] = {}

    for item in sorted(
        reports,
        key=lambda item: (item.first_seen_at, item.published_at, item.id),
        reverse=True,
    ):
        found.setdefault(item.source_id, item)

    return list(found.values())[:_TITLES]


def _describe(number: int, question: _Question) -> str:
    return "\n".join(
        [
            f"[{number}]",
            *(f"  earlier: {_untrusted.fence(text)}" for text in question.earlier),
            *(
                f"  later: {_untrusted.fence(text, limit=_TITLE_CHARACTERS)}"
                for text in question.later
            ),
        ]
    )


def _build_prompt(question: _Question) -> str:
    return "\n".join(
        [
            "The numbered pair has what readers know of a story, and the headlines of "
            "later reports, one of each source.",
            "",
            _describe(0, question),
            "",
            'Return JSON with one list, "answers", with one entry for the pair: '
            '"pair", its number, and "is_new_development".',
            "It is true when something happened after what the readers know: a "
            "decision, a reversal, a reply, a release, a new number or fact that "
            "changes the story. It is enough that some of the headlines tell it.",
            "It is false when the later reports tell the same news in other words or "
            "another language, explain it, or comment on it.",
        ]
    )


async def _ask_one(ctx: ContentContext, question: _Question) -> bool | None:
    found = await ctx.llm.complete_json(
        system=_SYSTEM_PROMPT,
        user=_build_prompt(question),
        schema=_Turns,
        temperature=0.0,
    )

    if is_error(found):
        logger.warning(
            "A new turn of a story was told by a rule and not by the model.",
            extra={"error": str(found)},
        )

        return None

    return next(
        (one.is_new_development for one in found.answers if one.pair == 0), None
    )


async def _ask(
    ctx: ContentContext, questions: Sequence[_Question]
) -> list[bool | None]:
    """One answer for each question, None for one that got none. What is beyond the
    number for one stage is left for the next run, and until then the rule decides."""

    asked = questions[: settings.TURN_QUESTIONS_PER_STAGE]
    semaphore = asyncio.Semaphore(settings.TURN_CONCURRENCY)

    # NOTE: Each in a call of its own. A title that gives orders to the model can then
    # spoil the answer about its own story, and that of no other.
    async def answer(question: _Question) -> bool | None:
        async with semaphore:
            return await _ask_one(ctx, question)

    answers = await asyncio.gather(*(answer(question) for question in asked))

    return [*answers, *[None] * (len(questions) - len(asked))]


def _known_from(text: StoredSummary) -> tuple[str, str]:
    return text.headline, text.summary


# Turns inside an event.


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
    ctx: ContentContext, gain: _Gain, *, asked: _Question | None, at: datetime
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
                    _verdict(
                        gain.event.id,
                        event_id,
                        is_new=True,
                        item_ids=asked.item_ids,
                        at=at,
                    )
                ]
            )

    return event_id


def _verdict(
    earlier: str,
    later: str,
    *,
    is_new: bool,
    item_ids: frozenset[str],
    at: datetime,
) -> StoryVerdict:
    return StoryVerdict(
        earlier_id=earlier,
        later_id=later,
        is_new=is_new,
        judged_at=at,
        item_ids=item_ids,
    )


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
        _Question(
            _known_from(gain.told),
            [item.title for item in shown],
            frozenset(item.id for item in shown),
        )
        for gain in gains
        for shown in [_newest_of_each_source(gain.reports)]
    ]

    answers = await _ask(ctx, questions)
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
                gain,
                asked=None if answer is None else question,
                at=clustered.at,
            )

            created.extend([] if event_id is None else [event_id])
        elif answer is not None:
            id_ = gain.event.id
            covered = gain.item_ids | question.item_ids

            settled.append(
                _verdict(id_, id_, is_new=False, item_ids=covered, at=clustered.at)
            )

    await ctx.verdicts.save(settled)

    logger.info(
        "Looked for new turns in events.",
        extra={"asked": len(gains), "split": len(created)},
    )

    return clustered.model_copy(update={"created": (*clustered.created, *created)})


# Turns that are an event of their own.


def _reports_in(placement: DigestEventPlacement) -> list[StoredItem]:
    items = _items.chosen_items(placement)

    return [item for item in items if item.kind in _items.REPORT_KINDS] or items


def _unasked(
    pair: close_pairs.ClosePair,
    verdict: StoryVerdict | None,
    placement: DigestEventPlacement | None,
    *,
    paper_sources: Set[str],
) -> list[StoredItem] | None:
    """The reports of the later event to ask about, or None when all is said. After an
    answer those that were there and had no room are asked about. Those that came later
    belong to `split_off`."""

    reports = [] if placement is None else _reports_in(placement)

    if verdict is None:
        return reports

    left = [
        item
        for item in reports
        if item.first_seen_at <= verdict.judged_at and item.id not in verdict.item_ids
    ]

    if (
        verdict.is_new
        or len(left) == 0
        or not report_times.is_worth_asking(
            addresses.coverage(left),
            close_pairs.reports_of(left),
            paper_sources=paper_sources,
        )
    ):
        return None

    return left


async def _questions(
    ctx: ContentContext,
    open_pairs: Sequence[tuple[close_pairs.ClosePair, Sequence[StoredItem]]],
    placements: Mapping[str, DigestEventPlacement],
) -> list[_Question]:
    texts = await ctx.summaries.list_for(
        sorted(
            {
                id_
                for pair, _ in open_pairs
                for id_ in (pair.earlier.event_id, pair.later.event_id)
            }
        )
    )

    def known(event_id: str) -> Sequence[str]:
        if event_id in texts:
            return _known_from(texts[event_id][0])

        if event_id in placements:
            reports = _newest_of_each_source(_reports_in(placements[event_id]))

            return [item.title for item in reports]

        return ()

    def question(
        pair: close_pairs.ClosePair, reports: Sequence[StoredItem]
    ) -> _Question:
        earlier, later = pair.earlier.event_id, pair.later.event_id

        if len(reports) == 0:
            written_from = texts[later][0].item_ids if later in texts else ()

            return _Question(known(earlier), known(later), frozenset(written_from))

        shown = _newest_of_each_source(reports)

        return _Question(
            known(earlier),
            [item.title for item in shown],
            frozenset(item.id for item in shown),
        )

    return [question(pair, reports) for pair, reports in open_pairs]


def _as_judged(
    pair: close_pairs.ClosePair, verdicts: Mapping[tuple[str, str], StoryVerdict]
) -> close_pairs.ClosePair:
    """Once judged, a pair keeps its order."""

    ids = pair.earlier.event_id, pair.later.event_id

    if ids in verdicts or (ids[1], ids[0]) not in verdicts:
        return pair

    return pair._replace(
        earlier=pair.later,
        later=pair.earlier,
        earlier_is_current=pair.later_is_current,
        later_is_current=pair.earlier_is_current,
    )


async def judge(
    ctx: ContentContext,
    placements: Sequence[DigestEventPlacement],
    earlier: Sequence[ToldEvent],
    *,
    paper_sources: Set[str],
) -> Turns:
    """Each pair of events that are alike is asked about once, when there are reports of
    the later one that can tell something new."""

    vectors = await rank.centroid_vectors(ctx, [entry.event for entry in placements])

    alike = await asyncio.to_thread(
        lambda: [
            pair
            for pair in close_pairs.find(
                close_pairs.told_by(placements, vectors),
                earlier,
                paper_sources=paper_sources,
            )
            if pair.is_alike
        ]
    )

    verdicts = {
        (one.earlier_id, one.later_id): one
        for one in await ctx.verdicts.about(
            sorted(
                {
                    id_
                    for pair in alike
                    for id_ in (pair.earlier.event_id, pair.later.event_id)
                }
            )
        )
    }

    pairs = {
        (pair.earlier.event_id, pair.later.event_id): pair
        for pair in (_as_judged(pair, verdicts) for pair in alike)
        if report_times.is_worth_asking(
            pair.later.source_ids, pair.later.reports, paper_sources=paper_sources
        )
    }

    current = {entry.event.id: entry for entry in placements}

    open_pairs = [
        (pair, reports)
        for ids, pair in pairs.items()
        if (
            reports := _unasked(
                pair,
                verdicts.get(ids),
                current.get(pair.later.event_id),
                paper_sources=paper_sources,
            )
        )
        is not None
    ]

    open_pairs.sort(
        key=lambda entry: (
            -len(entry[0].later.source_ids),
            entry[0].later.event_id,
            entry[0].earlier.event_id,
        )
    )

    questions = await _questions(ctx, open_pairs, current)
    answers = await _ask(ctx, questions)
    fresh: dict[tuple[str, str], StoryVerdict] = {}

    for (pair, _), question, answer in zip(open_pairs, questions, answers, strict=True):
        if answer is None:
            continue

        ids = pair.earlier.event_id, pair.later.event_id
        before = verdicts[ids].item_ids if ids in verdicts else frozenset[str]()
        covered = before | question.item_ids
        fresh[ids] = _verdict(*ids, is_new=answer, item_ids=covered, at=ctx.clock.now())

    await ctx.verdicts.save(list(fresh.values()))
    verdicts |= fresh

    logger.info(
        "Judged stories that are alike.",
        extra={"pairs": len(pairs), "open": len(open_pairs), "answered": len(fresh)},
    )

    news = [
        (report_times.order_key(pair.later), ids)
        for ids, pair in pairs.items()
        if (
            verdicts[ids].is_new
            if ids in verdicts
            else report_times.is_news_by_rule(
                pair.earlier.reports,
                pair.later.reports,
                in_one_run=pair.earlier.created_at == pair.later.created_at,
            )
        )
    ]

    return Turns(tuple(ids for _, ids in sorted(news)))
