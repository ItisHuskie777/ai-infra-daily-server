"""Feedback moves a source up and down a bounded weight ladder and a topic up and down
another (FR7.2). The steps are tested with boundary values at both ends of each
ladder, the four signals as a category partition, and "each link acts once" (FR7.2b)
by applying the same feedback twice and comparing the stored state."""

import pytest

from app.models import Feedback
from app.models import FeedbackSignal
from app.models import Interests
from app.models import Topic
from app.pipeline import feedback
from app.pipeline.feedback import FeedbackError
from app.result import is_error
from tests.fakes.world import World
from tests.integration.conftest import STORY_EVENT
from tests.integration.conftest import sent_story
from tests.integration.conftest import weights


def _feedback(
    world: World,
    signal: FeedbackSignal,
    *,
    event_id: str | None = STORY_EVENT,
    source_id: str | None = None,
) -> Feedback:
    return Feedback(
        created_at=world.clock.now(),
        digest_id="d1",
        event_id=event_id,
        item_id=None,
        source_id=source_id,
        signal=signal,
    )


async def _set_weight(world: World, source_id: str, weight: float) -> None:
    await world.ctx.sources.set_weight(source_id, weight=weight, now=world.clock.now())


@pytest.mark.requirement("FR7.2")
@pytest.mark.model("source")
class TestSourceWeightLadder:
    async def test_more_raises_every_source_of_the_event_by_one_step(
        self, world: World
    ) -> None:
        await sent_story(world)

        outcome = await feedback.apply_feedback(
            world.ctx, _feedback(world, FeedbackSignal.MORE_LIKE_THIS), Interests()
        )

        assert not is_error(outcome)
        assert outcome.source_weight_changes == (("alpha", 1.1), ("beta", 1.1))
        assert await weights(world) == {"alpha": 1.1, "beta": 1.1, "gamma": 1.0}

    async def test_less_lowers_every_source_of_the_event_by_a_larger_step(
        self, world: World
    ) -> None:
        await sent_story(world)

        outcome = await feedback.apply_feedback(
            world.ctx, _feedback(world, FeedbackSignal.LESS_LIKE_THIS), Interests()
        )

        assert not is_error(outcome)
        assert outcome.source_weight_changes == (("alpha", 0.85), ("beta", 0.85))
        assert await weights(world) == {"alpha": 0.85, "beta": 0.85, "gamma": 1.0}

    @pytest.mark.parametrize(
        ("signal", "before", "after"),
        [
            (FeedbackSignal.MORE_LIKE_THIS, 1.89, 1.99),
            (FeedbackSignal.MORE_LIKE_THIS, 1.9, 2.0),
            (FeedbackSignal.MORE_LIKE_THIS, 1.95, 2.0),
            (FeedbackSignal.MORE_LIKE_THIS, 2.0, 2.0),
            (FeedbackSignal.LESS_LIKE_THIS, 0.36, 0.21),
            (FeedbackSignal.LESS_LIKE_THIS, 0.35, 0.2),
            (FeedbackSignal.LESS_LIKE_THIS, 0.3, 0.2),
            (FeedbackSignal.LESS_LIKE_THIS, 0.2, 0.2),
        ],
    )
    async def test_the_weight_stops_at_the_ends_of_its_range(
        self, world: World, signal: FeedbackSignal, before: float, after: float
    ) -> None:
        await sent_story(world)
        await _set_weight(world, "gamma", before)

        outcome = await feedback.apply_feedback(
            world.ctx,
            _feedback(world, signal, event_id=None, source_id="gamma"),
            Interests(),
        )

        assert not is_error(outcome)
        assert (await weights(world))["gamma"] == after

        assert outcome.source_weight_changes == (
            () if before == after else (("gamma", after),)
        )

    async def test_feedback_on_a_source_alone_changes_no_keywords_or_topics(
        self, world: World
    ) -> None:
        await sent_story(world)
        interests = Interests(keywords_include=("vllm",))

        outcome = await feedback.apply_feedback(
            world.ctx,
            _feedback(
                world, FeedbackSignal.MORE_LIKE_THIS, event_id=None, source_id="gamma"
            ),
            interests,
        )

        assert not is_error(outcome)
        assert outcome.interests == interests
        assert await weights(world) == {"alpha": 1.0, "beta": 1.0, "gamma": 1.1}


@pytest.mark.requirement("FR7.2")
@pytest.mark.model("ladders")
class TestTopicsAndKeywords:
    @pytest.mark.parametrize(
        ("signal", "before", "after"),
        [
            (FeedbackSignal.MORE_LIKE_THIS, None, 1.15),
            (FeedbackSignal.MORE_LIKE_THIS, 1.45, 1.6),
            (FeedbackSignal.MORE_LIKE_THIS, 1.5, 1.6),
            (FeedbackSignal.MORE_LIKE_THIS, 1.6, 1.6),
            (FeedbackSignal.LESS_LIKE_THIS, None, 0.85),
            (FeedbackSignal.LESS_LIKE_THIS, 0.55, 0.4),
            (FeedbackSignal.LESS_LIKE_THIS, 0.5, 0.4),
            (FeedbackSignal.LESS_LIKE_THIS, 0.4, 0.4),
        ],
    )
    async def test_the_topic_of_the_event_moves_one_step_within_its_range(
        self,
        world: World,
        signal: FeedbackSignal,
        before: float | None,
        after: float,
    ) -> None:
        await sent_story(world)
        start = {Topic.POLICY: 1.2}

        if before is not None:
            start[Topic.AGENTS] = before

        outcome = await feedback.apply_feedback(
            world.ctx, _feedback(world, signal), Interests(topic_weights=start)
        )

        assert not is_error(outcome)

        assert outcome.interests.topic_weights == {
            Topic.POLICY: 1.2,
            Topic.AGENTS: after,
        }

    async def test_more_adds_the_title_keywords_and_stops_avoiding_them(
        self, world: World
    ) -> None:
        await sent_story(world)

        interests = Interests(
            keywords_include=("vllm",), keywords_exclude=("Release", "gossip")
        )

        outcome = await feedback.apply_feedback(
            world.ctx, _feedback(world, FeedbackSignal.MORE_LIKE_THIS), interests
        )

        assert not is_error(outcome)

        # "vllm" is already wanted, so the next three words of the title are taken.
        assert outcome.interests.keywords_include == (
            "vllm",
            "release",
            "adds",
            "batching",
        )

        assert outcome.interests.keywords_exclude == ("gossip",)

    async def test_less_adds_the_title_keywords_to_avoid_and_stops_favouring_them(
        self, world: World
    ) -> None:
        await sent_story(world)
        interests = Interests(keywords_include=("VLLM", "agents"))

        outcome = await feedback.apply_feedback(
            world.ctx, _feedback(world, FeedbackSignal.LESS_LIKE_THIS), interests
        )

        assert not is_error(outcome)
        assert outcome.interests.keywords_exclude == ("vllm", "release", "adds")
        assert outcome.interests.keywords_include == ("agents",)

    async def test_feedback_from_another_digest_moves_no_topic(
        self, world: World
    ) -> None:
        await sent_story(world)

        received = _feedback(world, FeedbackSignal.MORE_LIKE_THIS).model_copy(
            update={"digest_id": None}
        )

        outcome = await feedback.apply_feedback(world.ctx, received, Interests())

        assert not is_error(outcome)
        assert outcome.interests.topic_weights == {}
        assert outcome.source_weight_changes == (("alpha", 1.1), ("beta", 1.1))


@pytest.mark.requirement("FR7.2")
class TestMuteAndPin:
    async def test_mute_switches_the_source_off_and_blocks_it(
        self, world: World
    ) -> None:
        await sent_story(world)

        outcome = await feedback.apply_feedback(
            world.ctx,
            _feedback(
                world, FeedbackSignal.MUTE_SOURCE, event_id=None, source_id="beta"
            ),
            Interests(blocked_sources=("gamma",)),
        )

        assert not is_error(outcome)
        assert outcome.interests.blocked_sources == ("gamma", "beta")
        assert outcome.source_weight_changes == ()
        enabled = [source.id for source in await world.ctx.sources.list_enabled()]
        assert enabled == ["alpha", "gamma"]
        assert await weights(world) == {"alpha": 1.0, "beta": 1.0, "gamma": 1.0}

    async def test_muting_a_source_already_blocked_lists_it_once(
        self, world: World
    ) -> None:
        await sent_story(world)

        outcome = await feedback.apply_feedback(
            world.ctx,
            _feedback(
                world, FeedbackSignal.MUTE_SOURCE, event_id=None, source_id="beta"
            ),
            Interests(blocked_sources=("beta",)),
        )

        assert not is_error(outcome)
        assert outcome.interests.blocked_sources == ("beta",)

    async def test_pin_marks_the_thread_of_the_event(self, world: World) -> None:
        await sent_story(world)
        interests = Interests(keywords_include=("vllm",))

        outcome = await feedback.apply_feedback(
            world.ctx, _feedback(world, FeedbackSignal.PIN_THREAD), interests
        )

        thread = await world.ctx.threads.find_by_id("thr-abc")
        assert not is_error(outcome)
        assert not is_error(thread)
        assert outcome.interests == interests
        assert outcome.source_weight_changes == ()
        assert (thread.pinned, thread.pinned_query) == (True, "vllm release adds")
        assert await weights(world) == {"alpha": 1.0, "beta": 1.0, "gamma": 1.0}


@pytest.mark.requirement("FR7.2b")
class TestActsOnce:
    @pytest.mark.parametrize(
        "signal",
        [
            FeedbackSignal.MORE_LIKE_THIS,
            FeedbackSignal.LESS_LIKE_THIS,
            FeedbackSignal.PIN_THREAD,
        ],
    )
    async def test_the_same_feedback_again_changes_nothing(
        self, world: World, signal: FeedbackSignal
    ) -> None:
        await sent_story(world)

        first = await feedback.apply_feedback(
            world.ctx, _feedback(world, signal), Interests()
        )

        assert not is_error(first)
        after_first = await weights(world)
        writes = world.database.writes

        second = await feedback.apply_feedback(
            world.ctx, _feedback(world, signal), first.interests
        )

        assert second is FeedbackError.ALREADY_APPLIED
        assert await weights(world) == after_first
        # The only write of the second try is the refused feedback row.
        assert world.database.writes == writes + 1

    async def test_a_different_signal_on_the_same_event_still_acts(
        self, world: World
    ) -> None:
        await sent_story(world)

        await feedback.apply_feedback(
            world.ctx, _feedback(world, FeedbackSignal.MORE_LIKE_THIS), Interests()
        )

        outcome = await feedback.apply_feedback(
            world.ctx, _feedback(world, FeedbackSignal.LESS_LIKE_THIS), Interests()
        )

        assert not is_error(outcome)
        assert await weights(world) == {"alpha": 0.95, "beta": 0.95, "gamma": 1.0}


class TestRefusedFeedback:
    """Feedback that cannot be applied should leave no trace, so that the link still
    works once the cause is gone. `quiz.apply_answer` validates before it records;
    `apply_feedback` records first."""

    async def _rows(self, world: World) -> int:
        return len(await world.database.fetch_all("SELECT id FROM feedback"))

    @pytest.mark.requirement("FR7.2b")
    async def test_a_pin_that_finds_no_thread_does_not_use_up_the_link(
        self, world: World
    ) -> None:
        await sent_story(world, with_thread=False)

        outcome = await feedback.apply_feedback(
            world.ctx, _feedback(world, FeedbackSignal.PIN_THREAD), Interests()
        )

        assert outcome is FeedbackError.NOT_FOUND
        assert await self._rows(world) == 0

    async def test_feedback_without_a_target_is_not_recorded(
        self, world: World
    ) -> None:
        await sent_story(world)

        outcome = await feedback.apply_feedback(
            world.ctx,
            _feedback(world, FeedbackSignal.MORE_LIKE_THIS, event_id=None),
            Interests(),
        )

        assert outcome is FeedbackError.INVALID
        assert await self._rows(world) == 0

    async def test_an_unknown_event_is_an_error_value(self, world: World) -> None:
        await sent_story(world)

        outcome = await feedback.apply_feedback(
            world.ctx,
            _feedback(world, FeedbackSignal.MORE_LIKE_THIS, event_id="evt-missing"),
            Interests(),
        )

        assert outcome is FeedbackError.NOT_FOUND

    async def test_muting_an_unknown_source_is_an_error_value(
        self, world: World
    ) -> None:
        await sent_story(world)

        outcome = await feedback.apply_feedback(
            world.ctx,
            _feedback(
                world, FeedbackSignal.MUTE_SOURCE, event_id=None, source_id="nope"
            ),
            Interests(),
        )

        assert outcome is FeedbackError.NOT_FOUND

    async def test_a_mute_without_a_source_is_invalid(self, world: World) -> None:
        await sent_story(world)

        outcome = await feedback.apply_feedback(
            world.ctx, _feedback(world, FeedbackSignal.MUTE_SOURCE), Interests()
        )

        assert outcome is FeedbackError.INVALID
        assert len(await world.ctx.sources.list_enabled()) == 3

    async def test_a_pin_without_an_event_is_invalid(self, world: World) -> None:
        await sent_story(world)

        outcome = await feedback.apply_feedback(
            world.ctx,
            _feedback(
                world, FeedbackSignal.PIN_THREAD, event_id=None, source_id="alpha"
            ),
            Interests(),
        )

        assert outcome is FeedbackError.INVALID
