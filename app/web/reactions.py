from typing import override

from app import links
from app import logging
from app import settings
from app.links import ActionClaims
from app.links import FeedbackClaims
from app.links import QuizClaims
from app.models import SOURCE_WEIGHT_MAX
from app.models import SOURCE_WEIGHT_MIN
from app.models import DigestStyle
from app.models import FeedbackSignal
from app.pipeline import quiz
from app.pipeline import recommend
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


def verify[C: (FeedbackClaims, QuizClaims)](
    ctx: WebContext, token: str, *, kind: type[C]
) -> OnSuccess[C]:
    claims = links.verify_action(ctx.keys.link, token, kind=kind, now=ctx.clock.now())

    if claims is links.LinkError.EXPIRED:
        return ReactionError.EXPIRED

    return ReactionError.INVALID if is_error(claims) else claims


async def _source_id(ctx: WebContext, tag: str) -> str | None:
    """The source a link names, or the tag itself when the source has gone, so that a
    second use of the link is still known as one."""

    if tag == "":
        return None

    return next(
        (
            source_id
            for source_id in await ctx.sources.list_ids()
            if links.source_tag(source_id) == tag
        ),
        tag,
    )


async def _to_reaction(ctx: WebContext, claims: ActionClaims) -> Reaction:
    match claims:
        case FeedbackClaims():
            return Reaction(
                user_id=claims.user_id,
                delivery_id=claims.delivery_id,
                kind=ReactionKind.FEEDBACK,
                event_id=claims.event_id,
                source_id=await _source_id(ctx, claims.source_tag),
                signal=claims.signal,
            )
        case _:
            return Reaction(
                user_id=claims.user_id,
                delivery_id=claims.delivery_id,
                kind=ReactionKind.QUIZ,
                question=claims.question,
                answer=claims.answer,
            )


def _preferences_of(user: User) -> Preferences:
    return Preferences(
        timezone=user.timezone,
        delivery_hour=user.delivery_hour,
        digest_style=user.digest_style,
        interests=user.interests,
    )


async def _learn_from_story(
    ctx: WebContext, user: User, reaction: Reaction, *, is_more: bool
) -> OnSuccess[Preferences]:
    """Moves the weights of the source and the topics, which the reader sees on the
    preferences page. The words of a headline teach nothing: most are general, and the
    lists of words are the reader's own."""

    event_id, source_id = reaction.event_id, reaction.source_id
    story = None if event_id is None else await ctx.reactions.event_taste(event_id)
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

        interests = interests.model_copy(
            update={
                "topic_weights": recommend.adjust_topic_weights(
                    interests.topic_weights, story.topics, topic_step
                )
            }
        )

    return _preferences_of(user).model_copy(update={"interests": interests})


async def _learn_from_feedback(
    ctx: WebContext, user: User, reaction: Reaction
) -> OnSuccess[Preferences]:
    match reaction.signal:
        case FeedbackSignal.MORE_LIKE_THIS:
            return await _learn_from_story(ctx, user, reaction, is_more=True)
        case FeedbackSignal.LESS_LIKE_THIS:
            return await _learn_from_story(ctx, user, reaction, is_more=False)
        case FeedbackSignal.MUTE_SOURCE if reaction.source_id is not None:
            if not await ctx.user_sources.set_muted(
                user.id, reaction.source_id, muted=True
            ):
                return ReactionError.GONE

            return _preferences_of(user)
        case _:
            return ReactionError.INVALID


def _learn_from_answer(user: User, reaction: Reaction) -> OnSuccess[Preferences]:
    if reaction.question is None:
        return ReactionError.INVALID

    outcome = quiz.resolve_answer(
        reaction.question,
        reaction.answer or "",
        digest_style=user.digest_style,
        interests=user.interests,
    )

    if is_error(outcome):
        return ReactionError.INVALID

    return _preferences_of(user).model_copy(
        update={"digest_style": outcome.digest_style, "interests": outcome.interests}
    )


async def _learn(
    ctx: WebContext, user: User, reaction: Reaction
) -> OnSuccess[Preferences]:
    if reaction.kind is ReactionKind.QUIZ:
        return _learn_from_answer(user, reaction)

    return await _learn_from_feedback(ctx, user, reaction)


async def apply(ctx: WebContext, claims: ActionClaims) -> OnSuccess[DigestStyle]:
    """Applies a verified link once and returns the length the emails have now."""

    reaction = await _to_reaction(ctx, claims)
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


async def _apply(ctx: WebContext, reaction: Reaction) -> OnSuccess[DigestStyle]:
    async with ctx.database.atomic():
        # NOTE: The lock comes first, so a second answer of the reader waits here and
        # then reads what the first one stored. The version cannot change under it.
        user = await ctx.users.lock(reaction.user_id)

        if (
            user is None
            or user.status is not UserStatus.ACTIVE
            or not await ctx.delivery_history.belongs_to(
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
            learned.model_copy(
                update={"interests": preferences.within_bounds(learned.interests)}
            ),
            version=user.interests_version,
        )

    return learned.digest_style
