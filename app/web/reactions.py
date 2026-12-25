from typing import override

from app import links
from app import logging
from app import settings
from app.links import ActionClaims
from app.links import ActionPurpose
from app.models import SOURCE_WEIGHT_MAX
from app.models import SOURCE_WEIGHT_MIN
from app.models import FeedbackSignal
from app.models import Model
from app.models import Profile
from app.models import QuizQuestion
from app.pipeline import quiz
from app.pipeline import recommend
from app.pipeline import taste
from app.pipeline.taste import Direction
from app.repositories.reactions import Reaction
from app.repositories.reactions import ReactionKind
from app.repositories.users import Preferences
from app.repositories.users import User
from app.repositories.users import UserStatus
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error
from app.web import preferences
from app.web.context import WebContext

logger = logging.get_logger(__name__)

_SIGNALS = frozenset(signal.value for signal in FeedbackSignal)
_QUESTIONS = frozenset(question.value for question in QuizQuestion)
_CONFIRMATION = "Tomorrow's digest will take this into account."


class ReactionError(ServiceError):
    # Also for a delivery or a user that is not there, which must look the same.
    INVALID = "invalid"
    EXPIRED = "expired"
    # What the link is about has been removed since.
    GONE = "gone"
    ALREADY_APPLIED = "already_applied"

    @override
    def service(self) -> str:
        return "reactions"


class _Learned(Model):
    preferences: Preferences
    message: str


def verify(
    ctx: WebContext, token: str, *, purpose: ActionPurpose
) -> OnSuccess[ActionClaims]:
    """Reads the token alone, so opening a link says nothing about what is stored."""

    claims = links.verify_action(
        ctx.keys.link, token, purpose=purpose, now=ctx.clock.now()
    )

    if claims is links.LinkError.EXPIRED:
        return ReactionError.EXPIRED

    return ReactionError.INVALID if is_error(claims) else claims


def _to_reaction(claims: ActionClaims) -> Reaction | None:
    match claims.purpose, links.split_scope(claims.scope):
        case "feedback", (signal, event_id, source_id) if signal in _SIGNALS:
            return Reaction(
                user_id=claims.user_id,
                delivery_id=claims.delivery_id,
                kind=ReactionKind.FEEDBACK,
                event_id=event_id or None,
                source_id=source_id or None,
                signal=FeedbackSignal(signal),
            )
        case "quiz", (question, answer) if question in _QUESTIONS:
            return Reaction(
                user_id=claims.user_id,
                delivery_id=claims.delivery_id,
                kind=ReactionKind.QUIZ,
                question=QuizQuestion(question),
                answer=answer,
            )
        case _:
            return None


def _preferences_of(user: User) -> Preferences:
    return Preferences(
        timezone=user.timezone,
        delivery_hour=user.delivery_hour,
        digest_style=user.digest_style,
        interests=user.interests,
    )


async def _learn_from_story(
    ctx: WebContext, user: User, reaction: Reaction, direction: Direction
) -> OnSuccess[_Learned]:
    event_id, source_id = reaction.event_id, reaction.source_id
    story = None if event_id is None else await ctx.reactions.event_taste(event_id)
    is_more = direction == "more"
    is_source_known = False

    if source_id is not None:
        step = (
            settings.SOURCE_WEIGHT_STEP_UP
            if is_more
            else -settings.SOURCE_WEIGHT_STEP_DOWN
        )

        weight = await ctx.user_sources.weight(user.id, source_id) + step

        is_source_known = await ctx.user_sources.set_weight(
            user.id,
            source_id,
            min(SOURCE_WEIGHT_MAX, max(SOURCE_WEIGHT_MIN, round(weight, 3))),
        )

    if story is None and not is_source_known:
        return ReactionError.GONE

    interests = user.interests

    if story is not None:
        topic_step = settings.TOPIC_WEIGHT_STEP * (1 if is_more else -1)
        preferred = taste.with_preference(interests, story.headline, direction)

        interests = preferred.model_copy(
            update={
                "topic_weights": recommend.adjust_topic_weights(
                    preferred.topic_weights, story.topics, topic_step
                )
            }
        )

    return _Learned(
        preferences=_preferences_of(user).model_copy(update={"interests": interests}),
        message=_CONFIRMATION,
    )


async def _learn_from_feedback(
    ctx: WebContext, user: User, reaction: Reaction
) -> OnSuccess[_Learned]:
    match reaction.signal:
        case FeedbackSignal.MORE_LIKE_THIS:
            return await _learn_from_story(ctx, user, reaction, "more")
        case FeedbackSignal.LESS_LIKE_THIS:
            return await _learn_from_story(ctx, user, reaction, "less")
        case FeedbackSignal.MUTE_SOURCE if reaction.source_id is not None:
            if not await ctx.user_sources.set_muted(
                user.id, reaction.source_id, muted=True
            ):
                return ReactionError.GONE

            return _Learned(preferences=_preferences_of(user), message=_CONFIRMATION)
        case _:
            # NOTE: Version 4 has no pins of one reader, and no email offers one.
            return ReactionError.INVALID


def _learn_from_answer(user: User, reaction: Reaction) -> OnSuccess[_Learned]:
    if reaction.question is None:
        return ReactionError.INVALID

    outcome = quiz.resolve_answer(
        reaction.question,
        reaction.answer or "",
        Profile(
            email=user.email or "",
            timezone=user.timezone,
            delivery_hour=user.delivery_hour,
            digest_style=user.digest_style,
        ),
        user.interests,
    )

    if is_error(outcome):
        return ReactionError.INVALID

    return _Learned(
        preferences=Preferences(
            timezone=user.timezone,
            delivery_hour=user.delivery_hour,
            digest_style=outcome.profile.digest_style,
            interests=outcome.interests,
        ),
        message=outcome.message,
    )


async def _learn(
    ctx: WebContext, user: User, reaction: Reaction
) -> OnSuccess[_Learned]:
    if reaction.kind is ReactionKind.QUIZ:
        return _learn_from_answer(user, reaction)

    return await _learn_from_feedback(ctx, user, reaction)


async def apply(ctx: WebContext, claims: ActionClaims) -> OnSuccess[str]:
    """Applies a verified link once and returns the text to show."""

    reaction = _to_reaction(claims)

    if reaction is None:
        return ReactionError.INVALID

    outcome = await _apply(ctx, reaction)

    logger.info(
        "Email link used.",
        extra={
            "user_id": reaction.user_id,
            "kind": reaction.kind.value,
            "refused": str(outcome) if is_error(outcome) else None,
        },
    )

    return outcome


async def _apply(ctx: WebContext, reaction: Reaction) -> OnSuccess[str]:
    async with ctx.database.atomic():
        # NOTE: The lock comes first, so a second answer of the reader waits here and
        # then reads what the first one stored. The version cannot change under it.
        user = await ctx.users.lock(reaction.user_id)

        if (
            user is None
            or user.status is not UserStatus.ACTIVE
            or not await ctx.deliveries.belongs_to(
                reaction.delivery_id, user_id=user.id
            )
        ):
            return ReactionError.INVALID

        if await ctx.reactions.exists(reaction):
            return ReactionError.ALREADY_APPLIED

        learned = await _learn(ctx, user, reaction)

        if is_error(learned):
            return learned

        await ctx.reactions.add(ctx.ids.new(), reaction)

        await ctx.users.save_preferences(
            user.id,
            learned.preferences.model_copy(
                update={
                    "interests": preferences.within_bounds(
                        learned.preferences.interests
                    )
                }
            ),
            version=user.interests_version,
        )

    return learned.message
