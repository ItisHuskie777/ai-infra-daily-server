"""Feedback on an event with several sources, and feedback with parts missing.

Written after mutation analysis of `pipeline/feedback.py`. Three mutants showed cases
no test had: a source already at the end of its range must not stop the sources after
it from moving, "less" for a source alone has no headline to take keywords from, and
a mute without a source must be refused before anything is stored."""

import pytest

from app.models import Feedback
from app.models import FeedbackSignal
from app.models import Interests
from app.pipeline import feedback
from app.pipeline.feedback import FeedbackError
from app.result import is_error
from tests.fakes.adapters import make_item
from tests.fakes.world import World
from tests.integration.conftest import make_event
from tests.integration.conftest import weights

pytestmark = pytest.mark.requirement("FR7.2")

_EVENT = "evt-000000000000000000000000000feed"


async def _event_of_alpha_and_beta(world: World) -> None:
    now = world.clock.now()

    await make_event(
        world,
        _EVENT,
        [
            make_item("alpha", "first-report", published_at=now, title="Vllm ships"),
            make_item("beta", "second-report", published_at=now, title="Vllm ships"),
        ],
    )


def _on_event(world: World, signal: FeedbackSignal) -> Feedback:
    return Feedback(
        created_at=world.clock.now(),
        digest_id=None,
        event_id=_EVENT,
        item_id=None,
        source_id=None,
        signal=signal,
    )


@pytest.mark.parametrize(
    ("signal", "limit", "moved"),
    [
        (FeedbackSignal.MORE_LIKE_THIS, 2.0, 1.1),
        (FeedbackSignal.LESS_LIKE_THIS, 0.2, 0.85),
    ],
)
async def test_a_source_at_the_end_of_its_range_does_not_stop_the_next_one(
    world: World, signal: FeedbackSignal, limit: float, moved: float
) -> None:
    await _event_of_alpha_and_beta(world)
    await world.ctx.sources.set_weight("alpha", weight=limit, now=world.clock.now())

    outcome = await feedback.apply_feedback(
        world.ctx, _on_event(world, signal), Interests()
    )

    assert not is_error(outcome)
    assert await weights(world) == {"alpha": limit, "beta": moved, "gamma": 1.0}
    assert outcome.source_weight_changes == (("beta", moved),)


async def test_less_for_a_source_alone_adds_no_keyword(world: World) -> None:
    received = Feedback(
        created_at=world.clock.now(),
        digest_id=None,
        event_id=None,
        item_id=None,
        source_id="alpha",
        signal=FeedbackSignal.LESS_LIKE_THIS,
    )

    outcome = await feedback.apply_feedback(world.ctx, received, Interests())

    assert not is_error(outcome)
    assert outcome.interests.keywords_exclude == ()
    assert outcome.interests.keywords_include == ()
    assert (await weights(world))["alpha"] == 0.85


async def test_a_mute_without_a_source_is_refused_and_leaves_no_row(
    world: World,
) -> None:
    await _event_of_alpha_and_beta(world)

    outcome = await feedback.apply_feedback(
        world.ctx, _on_event(world, FeedbackSignal.MUTE_SOURCE), Interests()
    )

    assert outcome is FeedbackError.INVALID
    assert await world.database.fetch_all("SELECT id FROM feedback") == []
