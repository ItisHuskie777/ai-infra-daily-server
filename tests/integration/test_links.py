"""The functions behind the email links are tested as a decision table: one row per
reason a link is refused (FR7.2) and one for the link that acts. Each refused row also
checks that nothing was stored, and the accepted row is followed a second time to show
that a link acts once (FR7.2b). The expiry is tested one second either side."""

import asyncio
from collections.abc import Awaitable
from collections.abc import Callable
from datetime import datetime
from datetime import timedelta

import pytest

from app import settings
from app.models import DigestStyle
from app.models import TechnicalDepth
from app.models import Topic
from app.pipeline import feedback_token
from app.pipeline import links
from app.pipeline.links import LinkError
from app.result import is_error
from tests.fakes.database import InjectedFault
from tests.fakes.world import World
from tests.fakes.world import build_world
from tests.instrumentation import invariants
from tests.integration.conftest import STORY_EVENT
from tests.integration.conftest import sent_story
from tests.integration.conftest import weights

_SECRET = settings.FEEDBACK_SECRET


def _token(
    world: World,
    scope: str,
    *,
    secret: str = _SECRET,
    digest_id: str = "d1",
    expires_at: datetime | None = None,
) -> str:
    return feedback_token.sign(
        secret,
        digest_id=digest_id,
        expires_at=expires_at or world.clock.now() + timedelta(days=14),
        scope=scope,
    )


async def _follow_feedback(
    world: World,
    *,
    signal: str = "more_like_this",
    event_id: str | None = STORY_EVENT,
    source_id: str | None = None,
    item_id: str | None = None,
    token: str | None = None,
    secret: str = _SECRET,
) -> str:
    scope = feedback_token.feedback_scope(signal, event_id, source_id, item_id)

    return await links.apply_feedback_link(
        world.ctx,
        secret=secret,
        token=_token(world, scope) if token is None else token,
        signal=signal,
        event_id=event_id,
        source_id=source_id,
        item_id=item_id,
    )


async def _follow_quiz(
    world: World, question: str, answer: str, *, token: str | None = None
) -> str:
    return await links.apply_quiz_link(
        world.ctx,
        secret=_SECRET,
        token=token or _token(world, feedback_token.quiz_scope(question, answer)),
        question=question,
        answer=answer,
    )


async def _nothing_stored(world: World) -> bool:
    feedback = await world.database.fetch_all("SELECT id FROM feedback")
    answers = await world.database.fetch_all("SELECT digest_id FROM quiz_answers")
    preferences = await world.database.fetch_all("SELECT key FROM preferences")
    unchanged = await weights(world) == {"alpha": 1.0, "beta": 1.0, "gamma": 1.0}

    return feedback == [] and answers == [] and preferences == [] and unchanged


@pytest.mark.requirement("FR7.2")
class TestFeedbackLink:
    async def test_a_valid_link_acts_and_stores_the_new_interests(
        self, world: World
    ) -> None:
        items = await sent_story(world)

        message = await _follow_feedback(world, source_id="alpha", item_id=items[0].id)

        assert message == "Tomorrow's digest will take this into account."
        assert await weights(world) == {"alpha": 1.1, "beta": 1.1, "gamma": 1.0}
        interests = await world.ctx.preferences.interests()
        assert interests.keywords_include == ("vllm", "release", "adds")
        assert interests.topic_weights == {Topic.AGENTS: 1.15}

        rows = await world.database.fetch_all(
            "SELECT digest_id, event_id, source_id, item_id, signal FROM feedback"
        )

        assert rows == [
            {
                "digest_id": "d1",
                "event_id": STORY_EVENT,
                "source_id": "alpha",
                "item_id": items[0].id,
                "signal": "more_like_this",
            }
        ]

    @pytest.mark.requirement("FR7.2b")
    async def test_the_same_link_followed_again_changes_nothing(
        self, world: World
    ) -> None:
        await sent_story(world)
        await _follow_feedback(world)
        interests = await world.ctx.preferences.interests()

        again = await _follow_feedback(world)

        assert again is LinkError.ALREADY_APPLIED
        assert await weights(world) == {"alpha": 1.1, "beta": 1.1, "gamma": 1.0}
        assert await world.ctx.preferences.interests() == interests

    async def test_a_mute_link_switches_the_source_off(self, world: World) -> None:
        await sent_story(world)

        message = await _follow_feedback(
            world, signal="mute_source", event_id=None, source_id="beta"
        )

        assert message == "Tomorrow's digest will take this into account."
        assert (await world.ctx.preferences.interests()).blocked_sources == ("beta",)

        assert [s.id for s in await world.ctx.sources.list_enabled()] == [
            "alpha",
            "gamma",
        ]

    async def test_an_unknown_signal_is_refused_before_the_token_is_read(
        self, world: World
    ) -> None:
        await sent_story(world)

        assert await _follow_feedback(world, signal="delete_all") is LinkError.INVALID
        assert await _nothing_stored(world)

    @pytest.mark.parametrize("offset", [-1, 0])
    async def test_a_link_at_or_past_its_expiry_is_refused(
        self, world: World, offset: int
    ) -> None:
        await sent_story(world)
        scope = feedback_token.feedback_scope("more_like_this", STORY_EVENT, None, None)

        token = _token(
            world, scope, expires_at=world.clock.now() + timedelta(seconds=offset)
        )

        assert await _follow_feedback(world, token=token) is LinkError.EXPIRED
        assert await _nothing_stored(world)

    async def test_a_link_one_second_before_its_expiry_acts(self, world: World) -> None:
        await sent_story(world)
        scope = feedback_token.feedback_scope("more_like_this", STORY_EVENT, None, None)

        token = _token(
            world, scope, expires_at=world.clock.now() + timedelta(seconds=1)
        )

        assert not isinstance(await _follow_feedback(world, token=token), LinkError)

    async def test_a_token_for_another_signal_is_refused(self, world: World) -> None:
        await sent_story(world)
        scope = feedback_token.feedback_scope("more_like_this", STORY_EVENT, None, None)

        outcome = await _follow_feedback(
            world, signal="less_like_this", token=_token(world, scope)
        )

        assert outcome is LinkError.INVALID
        assert await _nothing_stored(world)

    async def test_a_token_for_another_target_is_refused(self, world: World) -> None:
        await sent_story(world)
        scope = feedback_token.feedback_scope("mute_source", None, "alpha", None)

        outcome = await _follow_feedback(
            world,
            signal="mute_source",
            event_id=None,
            source_id="beta",
            token=_token(world, scope),
        )

        assert outcome is LinkError.INVALID
        assert await _nothing_stored(world)

    async def test_a_quiz_token_does_not_open_a_feedback_link(
        self, world: World
    ) -> None:
        await sent_story(world)
        token = _token(world, feedback_token.quiz_scope("length", "less"))

        assert await _follow_feedback(world, token=token) is LinkError.INVALID

    async def test_a_token_signed_with_another_secret_is_refused(
        self, world: World
    ) -> None:
        await sent_story(world)
        scope = feedback_token.feedback_scope("more_like_this", STORY_EVENT, None, None)
        token = _token(world, scope, secret="another-secret-0123456789")

        assert await _follow_feedback(world, token=token) is LinkError.INVALID
        assert await _nothing_stored(world)

    @pytest.mark.parametrize("token", ["", "garbage", "a.b", "a.b.c"])
    async def test_text_that_is_not_a_token_is_refused(
        self, world: World, token: str
    ) -> None:
        await sent_story(world)

        assert await _follow_feedback(world, token=token) is LinkError.INVALID
        assert await _nothing_stored(world)

    async def test_with_no_secret_configured_every_link_is_refused(
        self, world: World
    ) -> None:
        await sent_story(world)
        scope = feedback_token.feedback_scope("more_like_this", STORY_EVENT, None, None)
        token = _token(world, scope, secret="")

        outcome = await _follow_feedback(world, token=token, secret="")

        assert outcome is LinkError.INVALID
        assert await _nothing_stored(world)

    async def test_a_link_into_a_digest_that_is_gone_is_refused(
        self, world: World
    ) -> None:
        await sent_story(world)
        scope = feedback_token.feedback_scope("more_like_this", STORY_EVENT, None, None)
        token = _token(world, scope, digest_id="d-gone")

        assert await _follow_feedback(world, token=token) is LinkError.UNKNOWN_TARGET
        assert await _nothing_stored(world)

    @pytest.mark.parametrize(
        ("event_id", "source_id", "item_id"),
        [
            ("evt-gone", None, None),
            (STORY_EVENT, "gone", None),
            (STORY_EVENT, "alpha", "0" * 64),
            (None, "gone", None),
        ],
    )
    async def test_a_correctly_signed_link_to_something_unknown_is_refused(
        self,
        world: World,
        event_id: str | None,
        source_id: str | None,
        item_id: str | None,
    ) -> None:
        await sent_story(world)

        outcome = await _follow_feedback(
            world, event_id=event_id, source_id=source_id, item_id=item_id
        )

        assert outcome is LinkError.UNKNOWN_TARGET
        assert await _nothing_stored(world)

    async def test_a_pin_on_an_event_without_a_thread_fails(self, world: World) -> None:
        await sent_story(world, with_thread=False)

        outcome = await _follow_feedback(world, signal="pin_thread")

        assert outcome is LinkError.FAILED
        assert await world.database.fetch_all("SELECT key FROM preferences") == []

    @pytest.mark.requirement("FR7.2d")
    async def test_a_link_that_died_at_its_last_write_acts_in_full_when_followed_again(
        self, world: World
    ) -> None:
        """This case was the half-applied link a code review found: the
        weights had moved, the keywords were lost and the link was used up. Every
        write of every kind of link is failed in turn at the end of this file."""

        await sent_story(world)
        # Writes of one link: the feedback row, two source weights, the interests.
        world.database.fail_at(4)

        with pytest.raises(InjectedFault):
            await _follow_feedback(world)

        assert await _nothing_stored(world)

        again = await _follow_feedback(world)

        assert again == "Tomorrow's digest will take this into account."
        assert await weights(world) == {"alpha": 1.1, "beta": 1.1, "gamma": 1.0}
        interests = await world.ctx.preferences.interests()
        assert interests.keywords_include == ("vllm", "release", "adds")
        assert await _follow_feedback(world) is LinkError.ALREADY_APPLIED


@pytest.mark.requirement("FR7.2")
class TestQuizLink:
    async def test_a_topic_answer_raises_the_topic(self, world: World) -> None:
        await sent_story(world)

        message = await _follow_quiz(world, "topics", "agents")

        assert message == "More on agents from now on."

        assert (await world.ctx.preferences.interests()).topic_weights == {
            Topic.AGENTS: 1.3
        }

        # The profile did not change, so it is not stored.
        rows = await world.database.fetch_all("SELECT key FROM preferences")
        assert rows == [{"key": "interests"}]

    async def test_a_fewer_topics_answer_lowers_the_topic(self, world: World) -> None:
        await sent_story(world)

        message = await _follow_quiz(world, "fewer_topics", "policy")

        assert message == "Less on safety and policy from now on."

        assert (await world.ctx.preferences.interests()).topic_weights == {
            Topic.POLICY: 0.7
        }

    async def test_a_length_answer_changes_the_edition(self, world: World) -> None:
        await sent_story(world)

        message = await _follow_quiz(world, "length", "more")

        assert message == "The digest edition is now deep."
        assert (await world.ctx.preferences.profile()).digest_style is DigestStyle.DEEP
        rows = await world.database.fetch_all("SELECT key FROM preferences")
        assert rows == [{"key": "profile"}]

    async def test_a_depth_answer_changes_the_depth(self, world: World) -> None:
        await sent_story(world)

        message = await _follow_quiz(world, "depth", "less")

        assert message == "Technical depth is now high-level."

        assert (
            await world.ctx.preferences.interests()
        ).technical_depth is TechnicalDepth.HIGH_LEVEL

    async def test_an_answer_of_same_stores_no_preference(self, world: World) -> None:
        await sent_story(world)

        message = await _follow_quiz(world, "length", "same")

        assert message == "The digest edition is now balanced."
        assert await world.database.fetch_all("SELECT key FROM preferences") == []
        answers = await world.database.fetch_all("SELECT answer FROM quiz_answers")
        assert answers == [{"answer": "same"}]

    @pytest.mark.requirement("FR7.2b")
    async def test_a_question_is_answered_once_per_digest(self, world: World) -> None:
        await sent_story(world)
        await _follow_quiz(world, "length", "more")

        same = await _follow_quiz(world, "length", "more")
        other = await _follow_quiz(world, "length", "less")

        assert same is LinkError.ALREADY_APPLIED
        assert other is LinkError.ALREADY_APPLIED
        assert (await world.ctx.preferences.profile()).digest_style is DigestStyle.DEEP

    async def test_an_unknown_question_is_refused(self, world: World) -> None:
        await sent_story(world)

        assert await _follow_quiz(world, "colour", "blue") is LinkError.INVALID
        assert await _nothing_stored(world)

    @pytest.mark.parametrize(
        ("question", "answer"),
        [("topics", "gossip"), ("length", "longer"), ("depth", "agents")],
    )
    async def test_an_answer_the_question_does_not_offer_is_refused_and_not_used_up(
        self, world: World, question: str, answer: str
    ) -> None:
        await sent_story(world)

        assert await _follow_quiz(world, question, answer) is LinkError.INVALID
        assert await _nothing_stored(world)

    async def test_an_expired_quiz_link_is_refused(self, world: World) -> None:
        await sent_story(world)

        token = _token(
            world,
            feedback_token.quiz_scope("length", "more"),
            expires_at=world.clock.now(),
        )

        outcome = await _follow_quiz(world, "length", "more", token=token)

        assert outcome is LinkError.EXPIRED
        assert await _nothing_stored(world)

    async def test_a_token_for_another_answer_is_refused(self, world: World) -> None:
        await sent_story(world)
        token = _token(world, feedback_token.quiz_scope("length", "less"))

        outcome = await _follow_quiz(world, "length", "more", token=token)

        assert outcome is LinkError.INVALID
        assert await _nothing_stored(world)

    async def test_a_quiz_link_into_a_digest_that_is_gone_is_refused(
        self, world: World
    ) -> None:
        await sent_story(world)

        token = _token(
            world, feedback_token.quiz_scope("length", "more"), digest_id="d-gone"
        )

        outcome = await _follow_quiz(world, "length", "more", token=token)

        assert outcome is LinkError.UNKNOWN_TARGET
        assert await _nothing_stored(world)


type _Link = Callable[[World], Awaitable[str]]

_STORED = (
    "sources",
    "threads",
    "events",
    "digests",
    "feedback",
    "preferences",
    "quiz_answers",
)
_LINKS: dict[str, _Link] = {
    "more": _follow_feedback,
    "less": lambda world: _follow_feedback(world, signal="less_like_this"),
    "mute": lambda world: _follow_feedback(
        world, signal="mute_source", event_id=None, source_id="beta"
    ),
    "pin": lambda world: _follow_feedback(world, signal="pin_thread"),
    "quiz topic": lambda world: _follow_quiz(world, "topics", "agents"),
    "quiz length": lambda world: _follow_quiz(world, "length", "more"),
    "quiz depth": lambda world: _follow_quiz(world, "depth", "less"),
}


async def _world_with_a_sent_story() -> World:
    world = await build_world()
    await sent_story(world)
    world.database.writes = 0

    return world


@pytest.mark.requirement("FR7.2d")
@pytest.mark.parametrize("fault", ["fail_at", "cancel_at"])
@pytest.mark.parametrize("link", list(_LINKS))
async def test_a_link_whose_write_fails_changes_nothing_and_can_be_followed_again(
    link: str, fault: str
) -> None:
    """A link is applied wholly or not at all (FR7.2d). Each write of the
    link fails in turn, as an error and as a cancellation. After the failure every
    stored row is as before, and following the link again leaves the same rows as
    following it once with no failure."""

    undisturbed = await _world_with_a_sent_story()
    assert not is_error(await _LINKS[link](undisturbed))
    writes = undisturbed.database.writes
    expected = await invariants.snapshot(undisturbed.database, _STORED)
    await undisturbed.close()
    assert writes >= 2

    for failing in range(1, writes + 1):
        world = await _world_with_a_sent_story()
        before = await invariants.snapshot(world.database, _STORED)
        getattr(world.database, fault)(failing)

        with pytest.raises((InjectedFault, asyncio.CancelledError)):
            await _LINKS[link](world)

        assert await invariants.snapshot(world.database, _STORED) == before, failing

        again = await _LINKS[link](world)

        assert not is_error(again), failing
        assert await invariants.snapshot(world.database, _STORED) == expected, failing
        await world.close()
