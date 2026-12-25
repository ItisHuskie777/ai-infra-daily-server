from collections.abc import Sequence
from typing import Literal
from typing import override

from app import logging
from app import settings
from app.context import AbstractContext
from app.models import SOURCE_WEIGHT_MAX
from app.models import SOURCE_WEIGHT_MIN
from app.models import EventWithItems
from app.models import Feedback
from app.models import FeedbackSignal
from app.models import Interests
from app.models import Model
from app.models import Source
from app.models import Topic
from app.pipeline import _keywords
from app.pipeline import recommend
from app.pipeline import threads
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error

logger = logging.get_logger(__name__)

type _Direction = Literal["more", "less"]


class FeedbackError(ServiceError):
    NOT_FOUND = "not_found"
    INVALID = "invalid"
    ALREADY_APPLIED = "already_applied"

    @override
    def service(self) -> str:
        return "feedback"


class FeedbackOutcome(Model):
    interests: Interests
    source_weight_changes: tuple[tuple[str, float], ...]


class _Preference(Model):
    direction: _Direction
    sources: tuple[Source, ...]
    title: str | None
    topics: tuple[Topic, ...] = ()


class _Mute(Model):
    source_id: str


class _Pin(Model):
    thread_id: str


class _Targets(Model):
    event: EventWithItems | None
    source: Source | None


type _Action = _Preference | _Mute | _Pin


def _clamp_weight(weight: float) -> float:
    return min(SOURCE_WEIGHT_MAX, max(SOURCE_WEIGHT_MIN, round(weight, 3)))


def _without_keywords(
    current: Sequence[str], keywords: Sequence[str]
) -> tuple[str, ...]:
    removed = set(keywords)

    return tuple(keyword for keyword in current if keyword.lower() not in removed)


async def _placed_topics(ctx: AbstractContext, feedback: Feedback) -> tuple[Topic, ...]:
    """Topics the ranking gave the event in the digest the feedback came from."""
    if feedback.digest_id is None:
        return ()

    for placement in await ctx.digests.list_placements(feedback.digest_id):
        if placement.event_id == feedback.event_id:
            return placement.topics

    return ()


async def _sources_of(
    ctx: AbstractContext, event: EventWithItems
) -> tuple[Source, ...]:
    """An item's source is a foreign key, so every id is among the stored sources."""
    stored = {source.id: source for source in await ctx.sources.list_all()}

    source_ids = dict.fromkeys(item.source_id for item in event.items)

    return tuple(stored[source_id] for source_id in source_ids)


async def _preference(
    ctx: AbstractContext,
    feedback: Feedback,
    event: EventWithItems | None,
    source: Source | None,
    direction: _Direction,
) -> OnSuccess[_Preference]:
    if event is not None:
        return _Preference(
            direction=direction,
            sources=await _sources_of(ctx, event),
            title=event.title,
            topics=await _placed_topics(ctx, feedback),
        )

    if source is not None:
        return _Preference(direction=direction, sources=(source,), title=None)

    return FeedbackError.INVALID


async def _stored_targets(
    ctx: AbstractContext, feedback: Feedback
) -> OnSuccess[_Targets]:
    event: EventWithItems | None = None
    source: Source | None = None

    if feedback.event_id is not None:
        found = await ctx.events.find_by_id(feedback.event_id)

        if is_error(found):
            return FeedbackError.NOT_FOUND

        event = found

    if feedback.source_id is not None:
        stored = await ctx.sources.find_by_id(feedback.source_id)

        if is_error(stored):
            return FeedbackError.NOT_FOUND

        source = stored

    return _Targets(event=event, source=source)


def _pin(event: EventWithItems | None) -> OnSuccess[_Pin]:
    if event is None:
        return FeedbackError.INVALID

    if event.thread_id is None:
        return FeedbackError.NOT_FOUND

    return _Pin(thread_id=event.thread_id)


async def _action_for(ctx: AbstractContext, feedback: Feedback) -> OnSuccess[_Action]:
    """What the feedback will do, worked out before anything is stored. An error when a
    target does not exist or the one its signal needs is missing; nothing after this
    can refuse."""
    targets = await _stored_targets(ctx, feedback)

    if is_error(targets):
        return targets

    event, source = targets.event, targets.source

    match feedback.signal:
        case FeedbackSignal.MORE_LIKE_THIS:
            return await _preference(ctx, feedback, event, source, "more")
        case FeedbackSignal.LESS_LIKE_THIS:
            return await _preference(ctx, feedback, event, source, "less")
        case FeedbackSignal.MUTE_SOURCE:
            return (
                FeedbackError.INVALID if source is None else _Mute(source_id=source.id)
            )
        case FeedbackSignal.PIN_THREAD:
            return _pin(event)


async def _adjust_weights(
    ctx: AbstractContext, sources: Sequence[Source], delta: float
) -> list[tuple[str, float]]:
    changes: list[tuple[str, float]] = []

    for source in sources:
        weight = _clamp_weight(source.weight + delta)

        if weight == source.weight:
            continue

        await ctx.sources.set_weight(source.id, weight=weight, now=ctx.clock.now())
        changes.append((source.id, weight))

    return changes


def _with_preference(
    interests: Interests, title: str | None, direction: _Direction
) -> Interests:
    if direction == "more":
        include = _keywords.extract_keywords(title or "", interests.keywords_include)

        return interests.model_copy(
            update={
                "keywords_include": (*interests.keywords_include, *include),
                "keywords_exclude": _without_keywords(
                    interests.keywords_exclude, include
                ),
            }
        )

    exclude = _keywords.extract_keywords(title or "", interests.keywords_exclude)

    return interests.model_copy(
        update={
            "keywords_exclude": (*interests.keywords_exclude, *exclude),
            "keywords_include": _without_keywords(interests.keywords_include, exclude),
        }
    )


async def _apply_preference(
    ctx: AbstractContext, action: _Preference, interests: Interests
) -> FeedbackOutcome:
    more = action.direction == "more"
    delta = (
        settings.SOURCE_WEIGHT_STEP_UP if more else -settings.SOURCE_WEIGHT_STEP_DOWN
    )
    changes = await _adjust_weights(ctx, action.sources, delta)
    step = settings.TOPIC_WEIGHT_STEP if more else -settings.TOPIC_WEIGHT_STEP
    preferred = _with_preference(interests, action.title, action.direction)

    return FeedbackOutcome(
        interests=preferred.model_copy(
            update={
                "topic_weights": recommend.adjust_topic_weights(
                    preferred.topic_weights, action.topics, step
                )
            }
        ),
        source_weight_changes=tuple(changes),
    )


async def _mute_source(
    ctx: AbstractContext, action: _Mute, interests: Interests
) -> FeedbackOutcome:
    await ctx.sources.set_enabled(action.source_id, enabled=False, now=ctx.clock.now())
    blocked = interests.blocked_sources

    if action.source_id not in blocked:
        blocked = (*blocked, action.source_id)

    return FeedbackOutcome(
        interests=interests.model_copy(update={"blocked_sources": blocked}),
        source_weight_changes=(),
    )


async def _pin_thread(
    ctx: AbstractContext, action: _Pin, interests: Interests
) -> FeedbackOutcome:
    # The thread id is a foreign key of the event, so the thread is there to pin.
    await threads.set_pinned(ctx, action.thread_id, pinned=True)

    return FeedbackOutcome(interests=interests, source_weight_changes=())


async def apply_feedback(
    ctx: AbstractContext, feedback: Feedback, interests: Interests
) -> OnSuccess[FeedbackOutcome]:
    """Feedback that has nothing to act on is refused and leaves no trace, so its link
    still works once the cause is gone. A link that already acted changes nothing
    (FR7.2b). The caller persists the interests, and makes this call and that write
    one unit with `database.atomic`, so a failure in either leaves the link unused."""
    action = await _action_for(ctx, feedback)

    if is_error(action):
        return action

    if is_error(await ctx.digests.record_feedback(feedback)):
        return FeedbackError.ALREADY_APPLIED

    match action:
        case _Preference():
            return await _apply_preference(ctx, action, interests)
        case _Mute():
            return await _mute_source(ctx, action, interests)
        case _Pin():
            return await _pin_thread(ctx, action, interests)
