import hashlib
from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta

from app import logging
from app import settings
from app.content import link_policy
from app.context import StageContext
from app.models import EventWithItems
from app.models import Interests
from app.models import Model
from app.models import RankedEvent
from app.models import Source
from app.models import SourceCategory
from app.models import Topic
from app.pipeline import _untrusted
from app.pipeline import rank
from app.pipeline import recommend
from app.pipeline.rank import Rubric

logger = logging.get_logger(__name__)

# Scores are stored after each round, so a run that is stopped keeps those it paid for.
_EVENTS_PER_ROUND = 120
_NEUTRAL = Interests()
_INTRODUCTION = (
    "You rank AI-news events for a digest that many people read. Score how much each "
    "event matters to the publication that the brief describes, from 0 (irrelevant) to "
    "1 (must read), and give a one-sentence rationale. "
)
_FIELD_RULE = (
    "Use the research topic only for work in the research field of the publication, as "
    "its description says. A paper outside that field is not research: tag it by its "
    "subject and score it below 0.2. "
)
_ANY_RESEARCH = "papers and studies: new methods, results and evaluations"
_FIELD_RESEARCH = (
    f"papers and studies in the publication's research field: {settings.RESEARCH_FIELD}"
)


class ScoredEvent(Model):
    event: RankedEvent
    # The judgement itself, from 0 to 1; `event.relevance_score` weighs it.
    relevance: float
    is_heuristic: bool


def rubric() -> Rubric:
    has_field = settings.RESEARCH_FIELD_ENABLED

    system_prompt = (
        f"{_INTRODUCTION}{rank.SCALE_RULE}{rank.FORUM_RULE}{rank.TAG_RULE}"
        f"{_FIELD_RULE if has_field else ''}{_untrusted.RULE}"
    )

    preface = ("Editorial brief:", settings.EDITORIAL_BRIEF)

    topics = {
        **recommend.TOPIC_DESCRIPTIONS,
        Topic.RESEARCH: _FIELD_RESEARCH if has_field else _ANY_RESEARCH,
    }

    material = [system_prompt, *preface, *(f"{key}: {topics[key]}" for key in topics)]

    return Rubric(
        system_prompt=system_prompt,
        preface=preface,
        topics=tuple(topics.items()),
        identity=hashlib.sha256("\n".join(material).encode()).hexdigest(),
    )


def editorial_score(
    event: EventWithItems,
    *,
    relevance: float,
    topics: Sequence[Topic],
    sources: dict[str, Source],
    now: datetime,
) -> float:
    """The recommendation score of a reader who has set nothing."""

    signals = recommend.signals_for(
        event, relevance=relevance, topics=topics, sources=sources, now=now
    )

    return recommend.score(signals, _NEUTRAL)


def _topics_of(
    event: EventWithItems, topics: tuple[Topic, ...], paper_sources: set[str]
) -> tuple[Topic, ...] | None:
    if not settings.RESEARCH_FIELD_ENABLED:
        return topics

    return rank.topics_in_field(event, topics, paper_sources)


async def score_window(
    ctx: StageContext, sources: dict[str, Source]
) -> list[ScoredEvent]:
    """Every event of the window, best first."""

    now = ctx.clock.now()

    stored = await ctx.events.list_updated_since(
        now - timedelta(hours=settings.EVENT_WINDOW_HOURS)
    )

    events = [
        allowed
        for event in stored
        if (allowed := link_policy.allowed_items(event)) is not None
    ]

    paper_sources = {
        source.id
        for source in sources.values()
        if source.category is SourceCategory.PAPER
    }

    judged_by = rubric()
    scored: list[ScoredEvent] = []

    for start in range(0, len(events), _EVENTS_PER_ROUND):
        chunk = events[start : start + _EVENTS_PER_ROUND]
        judgements = await rank.judge(ctx, judged_by, chunk, sources)

        for event in chunk:
            judgement = judgements[event.id]
            topics = _topics_of(event, judgement.topics, paper_sources)

            if topics is None:
                continue

            score = editorial_score(
                event,
                relevance=judgement.relevance,
                topics=topics,
                sources=sources,
                now=now,
            )

            scored.append(
                ScoredEvent(
                    event=RankedEvent(
                        **event.model_dump(),
                        relevance_score=score,
                        rationale=judgement.rationale,
                        thread=None,
                        topics=topics,
                    ),
                    relevance=judgement.relevance,
                    is_heuristic=not judgement.from_model,
                )
            )

    scored.sort(key=lambda entry: (-entry.event.relevance_score, entry.event.id))

    logger.info(
        "Scored the event window.",
        extra={
            "events": len(events),
            "scored": len(scored),
            "without_model": sum(entry.is_heuristic for entry in scored),
        },
    )

    return scored
