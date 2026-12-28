import asyncio
from collections.abc import Collection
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

_QUESTIONS_PER_CALL = 10
_TITLES = 4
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


class Turns(NamedTuple):
    """Pairs of events that are alike, the earlier one first, of which the later one is
    news to those who had the earlier one. Any other that is alike is a repetition."""

    news: frozenset[tuple[str, str]]

    def order_of(self, first: str, second: str) -> tuple[str, str] | None:
        """The two in their order, or None when neither is news after the other."""

        return next(
            (pair for pair in ((first, second), (second, first)) if pair in self.news),
            None,
        )


NOTHING_JUDGED = Turns(frozenset())


def _is_news_by_rule(earlier: datetime, later: datetime, *, sources: int) -> bool:
    """Without the model. Vectors cannot tell a late report from a new turn. Many
    reports that begin half a day later are more often a turn, and to tell a story twice
    does less harm than to keep a turn from everybody."""

    return sources >= settings.FOLLOW_UP_MIN_SOURCES and later >= earlier + timedelta(
        hours=settings.FOLLOW_UP_AFTER_HOURS
    )


def _describe(number: int, question: _Question) -> str:
    return "\n".join(
        [
            f"[{number}]",
            *(f"  earlier: {_untrusted.fence(text)}" for text in question.earlier),
            *(f"  later: {_untrusted.fence(text)}" for text in question.later),
        ]
    )


def _build_prompt(questions: Sequence[_Question]) -> str:
    return "\n".join(
        [
            "Each numbered pair has what readers know of a story, and the headlines of "
            "later reports.",
            "",
            *(_describe(number, one) for number, one in enumerate(questions)),
            "",
            'Return JSON with one list, "answers", with one entry for every pair: '
            '"pair", its number, and "is_new_development".',
            "It is true when something happened after what the readers know: a "
            "decision, a reversal, a reply, a release, a new number or fact that "
            "changes the story.",
            "It is false when the later reports tell the same news in other words or "
            "another language, explain it, or comment on it.",
        ]
    )


async def _ask_once(
    ctx: ContentContext, questions: Sequence[_Question]
) -> list[bool | None]:
    found = await ctx.llm.complete_json(
        system=_SYSTEM_PROMPT,
        user=_build_prompt(questions),
        schema=_Turns,
        temperature=0.0,
    )

    if is_error(found):
        logger.warning(
            "New turns of stories were told by a rule and not by the model.",
            extra={"error": str(found), "pairs": len(questions)},
        )

        return [None] * len(questions)

    answers = {answer.pair: answer.is_new_development for answer in found.answers}

    return [answers.get(number) for number in range(len(questions))]


async def _ask(
    ctx: ContentContext, questions: Sequence[_Question]
) -> list[bool | None]:
    """One answer for each question, None for one that got none. What is beyond the
    number for one stage is left for the next run, and until then the rule decides."""

    asked = questions[: settings.TURN_QUESTIONS_PER_STAGE]

    replies = await asyncio.gather(
        *(
            _ask_once(ctx, asked[start : start + _QUESTIONS_PER_CALL])
            for start in range(0, len(asked), _QUESTIONS_PER_CALL)
        )
    )

    answers = [answer for reply in replies for answer in reply]

    return [*answers, *[None] * (len(questions) - len(asked))]


def _known_from(text: StoredSummary) -> tuple[str, str]:
    return text.headline, text.summary


# Turns inside an event.


class _Gain(NamedTuple):
    """What an event has gained since its readers were told of it."""

    event: Event
    told: StoredSummary
    first_report_at: datetime
    # At addresses of their own, oldest first.
    reports: Sequence[StoredItem]
    # The reports, and what others say at their addresses.
    moving: Sequence[StoredItem]


def _gain_of(
    event: Event,
    items: Sequence[StoredItem],
    texts: Sequence[StoredSummary],
    *,
    judged_at: datetime | None,
) -> _Gain | None:
    if len(texts) == 0:
        return None

    # The texts are in order, newest first.
    since = max(texts[-1].created_at, judged_at or texts[-1].created_at)
    told = next(text for text in texts if text.created_at <= since)
    before = [item for item in items if item.first_seen_at <= since]
    known = {item.canonical_url for item in before}

    reports = sorted(
        (
            item
            for item in items
            if item.first_seen_at > since
            and item.kind in _items.REPORT_KINDS
            and item.canonical_url not in known
            and item.id != event.centroid_item_id
        ),
        key=lambda item: (item.published_at, item.id),
    )

    if (
        len(before) == 0
        or len(addresses.coverage(reports)) < settings.FOLLOW_UP_MIN_SOURCES
    ):
        return None

    moved = {item.canonical_url for item in reports}

    return _Gain(
        event=event,
        told=told,
        first_report_at=min(item.published_at for item in before),
        reports=reports,
        moving=[item for item in items if item.canonical_url in moved],
    )


async def _gains(ctx: ContentContext, event_ids: Sequence[str]) -> list[_Gain]:
    events = await ctx.events.find_many(event_ids)
    items = await ctx.items.list_by_events(event_ids)
    texts = await ctx.summaries.list_for(event_ids)

    judged = {
        verdict.later_id: verdict.judged_at
        for verdict in await ctx.verdicts.about(event_ids)
        if verdict.earlier_id == verdict.later_id
    }

    found = [
        _gain_of(
            events[id_],
            items.get(id_, ()),
            texts.get(id_, ()),
            judged_at=judged.get(id_),
        )
        for id_ in event_ids
        if id_ in events
    ]

    gains = [gain for gain in found if gain is not None]
    gains.sort(key=lambda gain: (-len(gain.reports), gain.event.id))

    return gains


async def _split(ctx: ContentContext, gain: _Gain, *, is_judged: bool) -> str | None:
    """Gives the reports an event of their own, in the thread of the old one."""

    first = gain.reports[0]
    event_id = cluster.event_id_for(first.id)

    # The item had made an event before and was moved to this one.
    if event_id in await ctx.events.find_many([event_id]):
        return None

    now = ctx.clock.now()

    async with ctx.database.atomic():
        await ctx.events.create(
            Event(
                id=event_id,
                thread_id=gain.event.thread_id,
                title=first.title,
                created_at=now,
                updated_at=now,
                centroid_item_id=first.id,
            )
        )

        await ctx.items.assign_event([item.id for item in gain.moving], event_id)

        if is_judged:
            await ctx.verdicts.save([_verdict(gain.event.id, event_id, True, now)])

    return event_id


def _verdict(earlier: str, later: str, is_new: bool, at: datetime) -> StoryVerdict:
    return StoryVerdict(earlier_id=earlier, later_id=later, is_new=is_new, judged_at=at)


async def split_off(
    ctx: ContentContext, clustered: ClusterOutcome, *, withdrawn: Collection[str]
) -> ClusterOutcome:
    """Clustering joins the reports of a new turn to the event of the story when they
    are near enough, and there nobody who had the story would learn of them. So an event
    that has gained reports of several sources since it was told is looked at, and a new
    turn becomes an event of its own."""

    gains = await _gains(
        ctx, [event_id for event_id in clustered.updated if event_id not in withdrawn]
    )

    answers = await _ask(
        ctx,
        [
            _Question(
                _known_from(gain.told), [item.title for item in gain.reports[:_TITLES]]
            )
            for gain in gains
        ],
    )

    created: list[str] = []
    settled: list[StoryVerdict] = []

    for gain, answer in zip(gains, answers, strict=True):
        is_new = answer

        if is_new is None:
            is_new = _is_news_by_rule(
                gain.first_report_at,
                gain.reports[0].published_at,
                sources=len(addresses.coverage(gain.reports)),
            )

        if is_new:
            event_id = await _split(ctx, gain, is_judged=answer is not None)
            created.extend([] if event_id is None else [event_id])
        elif answer is not None:
            id_ = gain.event.id
            settled.append(_verdict(id_, id_, False, ctx.clock.now()))

    await ctx.verdicts.save(settled)

    logger.info(
        "Looked for new turns in events.",
        extra={"asked": len(gains), "split": len(created)},
    )

    return clustered.model_copy(update={"created": (*clustered.created, *created)})


# Turns that are an event of their own.


async def _questions(
    ctx: ContentContext,
    pairs: Sequence[close_pairs.ClosePair],
    placements: Sequence[DigestEventPlacement],
) -> list[_Question]:
    titles = {
        entry.event.id: [item.title for item in _items.chosen_items(entry)[:_TITLES]]
        for entry in placements
    }

    texts = await ctx.summaries.list_for(
        list(
            {
                id_
                for pair in pairs
                for id_ in (pair.earlier.event_id, pair.later.event_id)
            }
        )
    )

    def known(event_id: str) -> Sequence[str]:
        return (
            _known_from(texts[event_id][0])
            if event_id in texts
            else titles.get(event_id, ())
        )

    return [
        _Question(
            known(pair.earlier.event_id),
            titles.get(pair.later.event_id) or known(pair.later.event_id),
        )
        for pair in pairs
    ]


async def judge(
    ctx: ContentContext,
    placements: Sequence[DigestEventPlacement],
    earlier: Sequence[ToldEvent],
    *,
    paper_sources: Set[str],
) -> Turns:
    """Each pair of events that are alike is asked about once, when several sources
    report the later one: a lone late report is a repetition."""

    vectors = await rank.centroid_vectors(ctx, [entry.event for entry in placements])

    pairs = await asyncio.to_thread(
        lambda: [
            pair
            for pair in close_pairs.find(
                close_pairs.told_by(placements, vectors),
                earlier,
                paper_sources=paper_sources,
            )
            if pair.is_alike
            and len(pair.later.source_ids) >= settings.FOLLOW_UP_MIN_SOURCES
        ]
    )

    verdicts = {
        (one.earlier_id, one.later_id): one.is_new
        for one in await ctx.verdicts.about(
            sorted({pair.later.event_id for pair in pairs})
        )
    }

    open_pairs = [
        pair
        for pair in pairs
        if (pair.earlier.event_id, pair.later.event_id) not in verdicts
    ]

    open_pairs.sort(
        key=lambda pair: (
            -len(pair.later.source_ids),
            pair.later.event_id,
            pair.earlier.event_id,
        )
    )

    answers = await _ask(ctx, await _questions(ctx, open_pairs, placements))

    fresh = [
        _verdict(pair.earlier.event_id, pair.later.event_id, answer, ctx.clock.now())
        for pair, answer in zip(open_pairs, answers, strict=True)
        if answer is not None
    ]

    await ctx.verdicts.save(fresh)
    verdicts.update({(one.earlier_id, one.later_id): one.is_new for one in fresh})

    logger.info(
        "Judged stories that are alike.",
        extra={"pairs": len(pairs), "open": len(open_pairs), "answered": len(fresh)},
    )

    return Turns(
        frozenset(
            ids
            for pair in pairs
            if verdicts.get(
                ids := (pair.earlier.event_id, pair.later.event_id),
                _is_news_by_rule(
                    pair.earlier.first_report_at,
                    pair.later.first_report_at,
                    sources=len(pair.later.source_ids),
                ),
            )
        )
    )
