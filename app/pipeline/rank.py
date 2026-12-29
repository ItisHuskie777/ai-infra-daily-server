import asyncio
import hashlib
import math
from collections.abc import Mapping
from collections.abc import Sequence

from pydantic import BaseModel
from pydantic import Field

from app import logging
from app import settings
from app.context import StageContext
from app.models import EventScore
from app.models import EventWithItems
from app.models import Model
from app.models import RankedEvent
from app.models import Source
from app.models import Thread
from app.models import Topic
from app.pipeline import _items
from app.pipeline import _untrusted
from app.result import is_error
from app.vectors import Vector

logger = logging.get_logger(__name__)

_RANK_BATCH_SIZE = 15
_ITEMS_PER_EVENT_IN_PROMPT = 5
# When a batch has this many events that are as good as thrown away, or most of it is
# below what any reader gets, they alone are asked about again, in parts of this size,
# and those answers are believed. A title that has the others thrown away and scores
# itself high is then not among them. One that scores itself low too reaches two others,
# which it could do without being noticed.
_SMALL_BATCH_SIZE = 3
# The parts of the instructions that do not depend on whom the events are ranked for.
SCALE_RULE = (
    "Use the whole range: most events deserve less than 0.6 "
    "and only a few per batch more than 0.8. "
)
FORUM_RULE = (
    "Forum posts that only ask a question, give an "
    "opinion, show off a personal setup or ask for help carry no news; score them "
    "below 0.3 unless the discussion reports something new. "
)
TAG_RULE = (
    "Also tag each event with one or two topics from the "
    "list given, using the topic keys exactly; put first the topic that says what "
    "kind of news the event is, since it decides the event's category. "
)
_MAX_TOPICS_PER_EVENT = 2
_SIGNATURE_LENGTH = 24
_TOPIC_VALUES = frozenset(topic.value for topic in Topic)
_HEURISTIC_BASE = 0.3
_HEURISTIC_PER_ENGAGEMENT_DECADE = 0.1


class _EventScore(BaseModel):
    event_id: str = Field(min_length=1)
    # NOTE: Unbounded and clamped later, so one out-of-range score does not reject the
    # whole sheet.
    relevance: float
    rationale: str
    # NOTE: Plain strings, so one unknown tag does not invalidate the whole sheet.
    topics: list[str] = Field(default_factory=list)


class _ScoreSheet(BaseModel):
    scores: list[_EventScore]


class Judgement(BaseModel):
    relevance: float
    rationale: str
    topics: tuple[Topic, ...] = ()
    # False for the keyword score that stands in when the model gives none.
    from_model: bool = True


class Rubric(Model):
    """What the model judges events against. A stored score is used again only while
    `identity`, which covers all of the rest, is the same."""

    system_prompt: str
    # Opens the prompt, before the topics and the events.
    preface: tuple[str, ...]
    topics: tuple[tuple[Topic, str], ...]
    identity: str


# Keyword cues for the heuristic fallback, so events keep a category without the model.
_TOPIC_KEYWORDS: dict[Topic, tuple[str, ...]] = {
    Topic.MODELS: ("model", "gpt", "claude", "gemini", "llama", "qwen", "release"),
    Topic.INFERENCE: ("inference", "serving", "latency", "quantiz", "tok/s", "vllm"),
    Topic.HARDWARE: ("gpu", "chip", "nvidia", "data center", "datacenter", "cuda"),
    Topic.TRAINING: ("training", "fine-tun", "finetun", "pretrain", "rl "),
    Topic.AGENTS: ("agent", "mcp", "tool use", "workflow"),
    Topic.TOOLING: ("library", "sdk", "cli", "framework", "open-source tool"),
    Topic.RESEARCH: ("arxiv", "paper", "researchers", "study"),
    Topic.OPEN_SOURCE: ("open-weight", "open weight", "open source", "hugging face"),
    Topic.POLICY: ("policy", "regulat", "law", "election", "safety", "lawsuit"),
    Topic.BUSINESS: ("funding", "raises", "acquire", "valuation", "ipo", "revenue"),
    Topic.PRODUCTS: ("launch", "app", "feature", "users"),
}


def _describe_event(event: EventWithItems, sources: Mapping[str, Source]) -> str:
    lines = [f"Event {event.id}: {_untrusted.fence(event.title)}"]

    for item in event.items[:_ITEMS_PER_EVENT_IN_PROMPT]:
        source = sources[item.source_id].name if item.source_id in sources else None
        author = "" if item.author is None else f", {item.author}"
        by = _untrusted.fence(author, limit=_untrusted.NAME_LIMIT)

        lines.append(
            f"  - [{item.kind}] {_untrusted.fence(item.title)} "
            f"({source or item.source_id}{by})"
        )

    return "\n".join(lines)


def _build_rank_prompt(
    rubric: Rubric,
    events: Sequence[EventWithItems],
    sources: Mapping[str, Source],
) -> str:
    lines = [
        *rubric.preface,
        "",
        "Topics (key: meaning):",
        *(f"  {topic.value}: {label}" for topic, label in rubric.topics),
        "",
        "Events:",
        *(_describe_event(event, sources) for event in events),
        "",
        "Return one score for every event id listed above, as `event_id`.",
    ]

    return "\n".join(lines)


def _known_topics(values: Sequence[str]) -> tuple[Topic, ...]:
    known = dict.fromkeys(
        Topic(value.strip().lower())
        for value in values
        if value.strip().lower() in _TOPIC_VALUES
    )

    return tuple(known)[:_MAX_TOPICS_PER_EVENT]


def _heuristic_score(event: EventWithItems) -> Judgement:
    """Engagement based stand-in for when the model is unavailable, with topics found
    by keywords."""

    text = "\n".join([event.title, *(item.title for item in event.items)]).lower()
    engagement = sum(_items.engagement_value(item) for item in event.items)

    return Judgement(
        relevance=_clamped(
            _HEURISTIC_BASE
            + _HEURISTIC_PER_ENGAGEMENT_DECADE * math.log10(1 + engagement)
        ),
        rationale=f"Heuristic score (model unavailable): engagement {engagement}.",
        topics=_heuristic_topics(text),
        from_model=False,
    )


def _clamped(relevance: float) -> float:
    return min(1.0, max(0.0, relevance))


def _heuristic_topics(text: str) -> tuple[Topic, ...]:
    hits = [
        (sum(text.count(cue) for cue in cues), topic)
        for topic, cues in _TOPIC_KEYWORDS.items()
    ]

    ordered = sorted((hit for hit in hits if hit[0] > 0), key=lambda hit: -hit[0])

    return tuple(topic for _, topic in ordered[:_MAX_TOPICS_PER_EVENT])


def _doubtful(
    events: Sequence[EventWithItems], scores: Mapping[str, Judgement]
) -> list[EventWithItems]:
    """One title in a batch can tell the model to score the others low. They can also be
    papers that deserve no better, so these events are only asked about again."""

    unwanted = [
        event
        for event in events
        if scores[event.id].relevance < settings.MIN_READER_RELEVANCE
    ]

    if len(unwanted) >= _SMALL_BATCH_SIZE and len(unwanted) * 2 > len(events):
        return unwanted

    worthless = [
        event
        for event in events
        if scores[event.id].relevance <= settings.MIN_RECOMMENDATION_SCORE
    ]

    return worthless if len(worthless) >= _SMALL_BATCH_SIZE else []


async def _score_batch(
    ctx: StageContext,
    rubric: Rubric,
    events: Sequence[EventWithItems],
    sources: Mapping[str, Source],
) -> dict[str, Judgement]:
    generated = await ctx.llm.complete_json(
        system=rubric.system_prompt,
        user=_build_rank_prompt(rubric, events, sources),
        schema=_ScoreSheet,
        temperature=0.0,
    )

    if is_error(generated):
        logger.warning(
            "Relevance scoring failed; falling back to heuristic scores.",
            extra={"error": str(generated), "events": len(events)},
        )

        return {event.id: _heuristic_score(event) for event in events}

    asked = {event.id for event in events}

    scores = {
        score.event_id: Judgement(
            relevance=_clamped(score.relevance),
            rationale=score.rationale,
            topics=_known_topics(score.topics),
        )
        for score in generated.scores
        if score.event_id in asked
    }

    for event in events:
        if event.id not in scores:
            logger.warning(
                "Model returned no score for event; using the heuristic score.",
                extra={"event_id": event.id},
            )

            scores[event.id] = _heuristic_score(event)

    return scores


def _signature(event: EventWithItems, rubric: Rubric) -> str:
    """Changes when the event gains or loses items or the rubric changes."""

    material = "\n".join([*sorted(item.id for item in event.items), rubric.identity])

    return hashlib.sha256(material.encode()).hexdigest()[:_SIGNATURE_LENGTH]


class DoubtBudget:
    """How many low scores the stage may still ask about again. The events come here in
    parts, and the limit is for all of them."""

    __slots__ = ("_left",)

    def __init__(self) -> None:
        self._left = settings.RANK_DOUBTED_PER_STAGE

    def take(self, events: Sequence[EventWithItems]) -> Sequence[EventWithItems]:
        taken = events[: self._left]
        self._left -= len(taken)

        return taken


async def judge(
    ctx: StageContext,
    rubric: Rubric,
    events: Sequence[EventWithItems],
    sources: Mapping[str, Source],
    *,
    budget: DoubtBudget,
) -> dict[str, Judgement]:
    """Reuses stored scores for unchanged events and scores the rest in concurrent
    batches; only scores that came from the model are stored."""

    signatures = {event.id: _signature(event, rubric) for event in events}
    cached = await ctx.events.scores(list(signatures))

    scores = {
        event_id: Judgement(
            relevance=stored.relevance,
            rationale=stored.rationale,
            topics=stored.topics,
        )
        for event_id, stored in cached.items()
        if stored.signature == signatures[event_id]
    }

    pending = [event for event in events if event.id not in scores]
    semaphore = asyncio.Semaphore(settings.RANK_CONCURRENCY)

    async def scored(batch: Sequence[EventWithItems]) -> dict[str, Judgement]:
        async with semaphore:
            return await _score_batch(ctx, rubric, batch, sources)

    async def score_all(
        waiting: Sequence[EventWithItems], *, size: int
    ) -> list[Sequence[EventWithItems]]:
        batches = [
            waiting[start : start + size] for start in range(0, len(waiting), size)
        ]

        for fresh in await asyncio.gather(*(scored(batch) for batch in batches)):
            scores.update(fresh)

        return batches

    batches = await score_all(pending, size=_RANK_BATCH_SIZE)
    doubtful = [event for batch in batches for event in _doubtful(batch, scores)]
    first = {event.id: scores[event.id] for event in doubtful}
    # NOTE: These answers replace the first and are not doubted, so this ends here.
    asked_again = budget.take(doubtful)
    await score_all(asked_again, size=_SMALL_BATCH_SIZE)

    # Without a second answer the first one counts. It is not kept, because a title that
    # gives orders to the model would have it kept for good.
    unsettled = {event.id for event in doubtful[len(asked_again) :]} | {
        id_ for id_ in first if not scores[id_].from_model
    }

    scores.update({id_: first[id_] for id_ in unsettled})

    await ctx.events.save_scores(
        {
            event.id: EventScore(
                relevance=scores[event.id].relevance,
                rationale=scores[event.id].rationale,
                topics=scores[event.id].topics,
                signature=signatures[event.id],
            )
            for event in pending
            if scores[event.id].from_model and event.id not in unsettled
        }
    )

    logger.info(
        "Scored events.",
        extra={
            "events": len(events),
            "reused": len(events) - len(pending),
            "doubted": len(doubtful),
            "unsettled": len(unsettled),
        },
    )

    return scores


def topics_in_field(
    event: EventWithItems, topics: tuple[Topic, ...], paper_sources: set[str]
) -> tuple[Topic, ...] | None:
    """An event reported only by paper feeds is filed under research when it is in the
    publication's research field and left out (None) when it is not; other events keep
    their topics."""

    if not all(item.source_id in paper_sources for item in event.items):
        return topics

    if Topic.RESEARCH not in topics:
        return None

    return (
        Topic.RESEARCH,
        *(topic for topic in topics if topic is not Topic.RESEARCH),
    )[:_MAX_TOPICS_PER_EVENT]


async def load_threads(
    ctx: StageContext, events: Sequence[EventWithItems]
) -> dict[str, Thread]:
    wanted = {event.thread_id for event in events if event.thread_id is not None}
    threads = await ctx.threads.find_many(sorted(wanted))

    for thread_id in sorted(wanted - threads.keys()):
        logger.warning(
            "Event refers to a missing thread.", extra={"thread_id": thread_id}
        )

    return threads


async def centroid_vectors(
    ctx: StageContext, events: Sequence[RankedEvent]
) -> dict[str, Vector]:
    return await ctx.events.centroid_vectors([event.id for event in events])
