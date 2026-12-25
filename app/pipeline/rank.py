import asyncio
import hashlib
import math
from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence

from pydantic import BaseModel
from pydantic import Field

from app import logging
from app import settings
from app.context import StageContext
from app.models import EventScore
from app.models import EventWithItems
from app.models import Interests
from app.models import Model
from app.models import RankedEvent
from app.models import Source
from app.models import SourceCategory
from app.models import Thread
from app.models import Topic
from app.pipeline import _items
from app.pipeline import _untrusted
from app.pipeline import recommend
from app.result import is_error
from app.vectors import Vector

logger = logging.get_logger(__name__)

_TOPIC_LINES = tuple(recommend.TOPIC_DESCRIPTIONS.items())

_RANK_BATCH_SIZE = 15
_ITEMS_PER_EVENT_IN_PROMPT = 5
# A batch is asked about again when at least this share of it is as good as thrown away.
_MAX_WORTHLESS_RATIO = 0.8
# Of fewer events, all can well be worthless.
_MIN_EVENTS_FOR_RATIO = 5
# In these parts, whose answers are believed. A batch then costs six calls instead of
# one, and a hostile title reaches two other events.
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
_RANK_SYSTEM_PROMPT = (
    "You rank AI-news events for one reader. Score how much each event matches the "
    "reader's interest profile, from 0 (irrelevant) to 1 (must read), and give a "
    f"one-sentence rationale. {SCALE_RULE}Where the profile is sparse, judge by "
    "how much the event matters to a practitioner who follows AI models, "
    f"infrastructure and tooling. {FORUM_RULE}{TAG_RULE}"
    "Use the research topic only for work in the reader's research field, as its "
    "description says. A paper outside that field is not research: tag it by its "
    "subject and score it below 0.2. " + _untrusted.RULE
)
_MAX_TOPICS_PER_EVENT = 2
_SIGNATURE_LENGTH = 24
# Part of every score signature, so changing the instructions or the topic list makes
# the model score events again instead of reusing scores given under the old ones.
_PROMPT_FINGERPRINT = hashlib.sha256(
    "\n".join(
        [_RANK_SYSTEM_PROMPT, *(f"{topic}: {text}" for topic, text in _TOPIC_LINES)]
    ).encode()
).hexdigest()
_PROFILE_FIELDS_SEEN_BY_MODEL = frozenset(
    {
        "topics",
        "keywords_include",
        "keywords_exclude",
        "followed_authors",
        "blocked_sources",
        "technical_depth",
    }
)
_TOPIC_VALUES = frozenset(topic.value for topic in Topic)
_HEURISTIC_BASE = 0.3
_HEURISTIC_PER_MATCH = 0.15
_HEURISTIC_PER_EXCLUDED = 0.25
_HEURISTIC_FOLLOWED_AUTHOR = 0.2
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
    # For the keyword score alone; the model sees `preface`.
    interests: Interests = Interests()


# Keyword cues for the heuristic fallback, so events keep a category without the model.
_TOPIC_KEYWORDS: dict[Topic, tuple[str, ...]] = {
    Topic.MODELS: ("model", "gpt", "claude", "gemini", "llama", "qwen", "release"),
    Topic.INFERENCE: ("inference", "serving", "latency", "quantiz", "tok/s", "vllm"),
    Topic.HARDWARE: ("gpu", "chip", "nvidia", "data center", "datacenter", "cuda"),
    Topic.TRAINING: ("training", "fine-tun", "finetun", "pretrain", "rl "),
    Topic.AGENTS: ("agent", "mcp", "tool use", "workflow"),
    Topic.TOOLING: ("library", "sdk", "cli", "framework", "open-source tool"),
    Topic.RESEARCH: settings.RESEARCH_FIELD_KEYWORDS,
    Topic.OPEN_SOURCE: ("open-weight", "open weight", "open source", "hugging face"),
    Topic.POLICY: ("policy", "regulat", "law", "election", "safety", "lawsuit"),
    Topic.BUSINESS: ("funding", "raises", "acquire", "valuation", "ipo", "revenue"),
    Topic.PRODUCTS: ("launch", "app", "feature", "users"),
}


def _describe_list(label: str, values: Sequence[str]) -> str:
    return f"{label}: {', '.join(values) if len(values) > 0 else '(none)'}"


def _describe_event(event: EventWithItems, sources: Mapping[str, Source]) -> str:
    lines = [f"Event {event.id}: {_untrusted.fence(event.title)}"]

    for item in event.items[:_ITEMS_PER_EVENT_IN_PROMPT]:
        source = sources[item.source_id].name if item.source_id in sources else None
        author = "" if item.author is None else f", {item.author}"

        lines.append(
            f"  - [{item.kind}] {_untrusted.fence(item.title)} "
            f"({source or item.source_id}{_untrusted.fence(author)})"
        )

    return "\n".join(lines)


def _reader_rubric(interests: Interests) -> Rubric:
    profile = interests.model_dump_json(include=set(_PROFILE_FIELDS_SEEN_BY_MODEL))

    return Rubric(
        system_prompt=_RANK_SYSTEM_PROMPT,
        preface=(
            "Reader profile:",
            _describe_list("Topics", interests.topics),
            _describe_list("Keywords to favour", interests.keywords_include),
            _describe_list("Keywords to avoid", interests.keywords_exclude),
            _describe_list("Followed authors", interests.followed_authors),
            _describe_list("Blocked sources", interests.blocked_sources),
            f"Technical depth: {interests.technical_depth}",
        ),
        topics=_TOPIC_LINES,
        # NOTE: Topic weights are applied after the model and are left out.
        identity=f"{profile}\n{_PROMPT_FINGERPRINT}",
        interests=interests,
    )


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


def _blocked_source_ids(interests: Interests, sources: Sequence[Source]) -> set[str]:
    blocked = {value.lower() for value in interests.blocked_sources}

    return {
        source.id
        for source in sources
        if source.id.lower() in blocked or source.name.lower() in blocked
    }


def _count_matches(text: str, keywords: Sequence[str]) -> int:
    return sum(1 for keyword in keywords if keyword.lower() in text)


def _heuristic_score(event: EventWithItems, interests: Interests) -> Judgement:
    """Keyword and engagement based stand-in for when the model is unavailable."""

    text = "\n".join([event.title, *(item.title for item in event.items)]).lower()
    matches = _count_matches(text, [*interests.topics, *interests.keywords_include])
    excluded = _count_matches(text, interests.keywords_exclude)
    followed = {author.lower() for author in interests.followed_authors}

    has_followed_author = any(
        item.author is not None and item.author.lower() in followed
        for item in event.items
    )

    engagement = sum(_items.engagement_value(item) for item in event.items)

    relevance = (
        _HEURISTIC_BASE
        + _HEURISTIC_PER_MATCH * matches
        - _HEURISTIC_PER_EXCLUDED * excluded
        + (_HEURISTIC_FOLLOWED_AUTHOR if has_followed_author else 0.0)
        + _HEURISTIC_PER_ENGAGEMENT_DECADE * math.log10(1 + engagement)
    )

    return Judgement(
        relevance=_clamped(relevance),
        rationale=(
            f"Heuristic score (model unavailable): {matches} keyword matches, "
            f"{excluded} excluded keywords, engagement {engagement}."
        ),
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


def _is_wiped_out(scores: Collection[Judgement]) -> bool:
    """One title in the batch can tell the model to score all others zero. It can also
    be fifteen papers that deserve no better, so the answer is only asked for again."""

    worthless = sum(
        score.relevance <= settings.MIN_RECOMMENDATION_SCORE for score in scores
    )

    return len(
        scores
    ) >= _MIN_EVENTS_FOR_RATIO and worthless >= _MAX_WORTHLESS_RATIO * len(scores)


async def _score_batch(
    ctx: StageContext,
    rubric: Rubric,
    events: Sequence[EventWithItems],
    sources: Mapping[str, Source],
) -> dict[str, Judgement] | None:
    """None when the answer is one to ask for again in small batches."""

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

        return {event.id: _heuristic_score(event, rubric.interests) for event in events}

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

    if _is_wiped_out(scores.values()):
        return None

    for event in events:
        if event.id not in scores:
            logger.warning(
                "Model returned no score for event; using the heuristic score.",
                extra={"event_id": event.id},
            )

            scores[event.id] = _heuristic_score(event, rubric.interests)

    return scores


def _signature(event: EventWithItems, rubric: Rubric) -> str:
    """Changes when the event gains or loses items or the rubric changes."""

    material = "\n".join([*sorted(item.id for item in event.items), rubric.identity])

    return hashlib.sha256(material.encode()).hexdigest()[:_SIGNATURE_LENGTH]


async def judge(
    ctx: StageContext,
    rubric: Rubric,
    events: Sequence[EventWithItems],
    sources: Mapping[str, Source],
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

    async def scored(batch: Sequence[EventWithItems]) -> dict[str, Judgement] | None:
        async with semaphore:
            return await _score_batch(ctx, rubric, batch, sources)

    async def score_all(
        waiting: Sequence[EventWithItems], *, size: int
    ) -> list[EventWithItems]:
        """Returns the events to ask about again."""

        batches = [
            waiting[start : start + size] for start in range(0, len(waiting), size)
        ]

        answers = await asyncio.gather(*(scored(batch) for batch in batches))
        again: list[EventWithItems] = []

        for batch, fresh in zip(batches, answers, strict=True):
            if fresh is None:
                again.extend(batch)
            else:
                scores.update(fresh)

        return again

    doubtful = await score_all(pending, size=_RANK_BATCH_SIZE)
    # NOTE: Too few in a batch to be doubted, so this ends here.
    await score_all(doubtful, size=_SMALL_BATCH_SIZE)

    await ctx.events.save_scores(
        {
            event.id: EventScore(
                relevance=scores[event.id].relevance,
                rationale=scores[event.id].rationale,
                topics=scores[event.id].topics,
                signature=signatures[event.id],
            )
            for event in pending
            if scores[event.id].from_model
        }
    )

    logger.info(
        "Scored events.",
        extra={
            "events": len(events),
            "reused": len(events) - len(pending),
            "asked_again": len(doubtful),
        },
    )

    return scores


def topics_in_field(
    event: EventWithItems, topics: tuple[Topic, ...], paper_sources: set[str]
) -> tuple[Topic, ...] | None:
    """An event reported only by paper feeds is filed under research when it is in the
    owner's research field and left out (None) when it is not; other events keep their
    topics."""

    if not all(item.source_id in paper_sources for item in event.items):
        return topics

    if Topic.RESEARCH not in topics:
        return None

    return (
        Topic.RESEARCH,
        *(topic for topic in topics if topic is not Topic.RESEARCH),
    )[:_MAX_TOPICS_PER_EVENT]


def _without_blocked(
    events: Sequence[EventWithItems], blocked: set[str]
) -> list[EventWithItems]:
    """Items from blocked sources are removed before scoring and display; an event left
    with nothing is dropped."""

    kept: list[EventWithItems] = []

    for event in events:
        items = tuple(item for item in event.items if item.source_id not in blocked)

        if len(items) > 0:
            kept.append(event.model_copy(update={"items": items}))

    return kept


async def load_threads(
    ctx: StageContext, events: Sequence[EventWithItems]
) -> dict[str, Thread]:
    threads: dict[str, Thread] = {}

    for thread_id in {
        event.thread_id for event in events if event.thread_id is not None
    }:
        found = await ctx.threads.find_by_id(thread_id)

        if is_error(found):
            logger.warning(
                "Event refers to a missing thread.", extra={"thread_id": thread_id}
            )

            continue

        threads[thread_id] = found

    return threads


async def centroid_vectors(
    ctx: StageContext, events: Sequence[RankedEvent]
) -> dict[str, Vector]:
    vectors: dict[str, Vector] = {}

    for event in events:
        if event.centroid_item_id is None:
            continue

        vector = await ctx.items.find_embedding(event.centroid_item_id)

        if vector is not None:
            vectors[event.id] = vector

    return vectors


async def rank_events(
    ctx: StageContext,
    interests: Interests,
    sources: Sequence[Source],
    events: Sequence[EventWithItems],
) -> list[RankedEvent]:
    """Scores events against the interest profile in model batches, turns each score
    into a recommendation score (source weight, topic taste, coverage, freshness,
    substance), holds back repeats of a story already ranked higher and drops events
    covered only by blocked sources (FR5.1). A model failure degrades to heuristic
    scores."""

    sources_by_id = {source.id: source for source in sources}
    eligible = _without_blocked(events, _blocked_source_ids(interests, sources))

    if len(eligible) == 0:
        return []

    scores = await judge(ctx, _reader_rubric(interests), eligible, sources_by_id)

    paper_sources = {
        source.id for source in sources if source.category is SourceCategory.PAPER
    }

    topics = {
        event.id: found
        for event in eligible
        if (found := topics_in_field(event, scores[event.id].topics, paper_sources))
        is not None
    }

    eligible = [event for event in eligible if event.id in topics]
    threads = await load_threads(ctx, eligible)
    now = ctx.clock.now()

    ranked = [
        RankedEvent(
            **event.model_dump(),
            relevance_score=recommend.score(
                recommend.signals_for(
                    event,
                    relevance=scores[event.id].relevance,
                    topics=topics[event.id],
                    sources=sources_by_id,
                    now=now,
                ),
                interests,
            ),
            rationale=scores[event.id].rationale,
            thread=None if event.thread_id is None else threads.get(event.thread_id),
            topics=topics[event.id],
        )
        for event in eligible
    ]

    ranked.sort(
        key=lambda event: (
            -event.relevance_score,
            -event.updated_at.timestamp(),
            event.id,
        )
    )

    pool = ranked[: settings.DIVERSIFY_POOL_SIZE]
    ranked = recommend.diversify(ranked, await centroid_vectors(ctx, pool))
    logger.info("Ranked events.", extra={"events": len(events), "ranked": len(ranked)})

    return ranked
