"""Every way feedback can lack something to act on is refused before the first write
(FR7.2b, defect D21). The table has one row per signal and per missing or unknown
target, and each row compares every stored row before and after, so a refusal that
came from a check placed after a write would show.

The last two tests are about the schema: an item cannot name a source that is not
stored and an event cannot name a thread that is not stored. With these and the
table, `apply_feedback` needs no check behind its first write."""

import sqlite3

import pytest

from app.models import Feedback
from app.models import FeedbackSignal
from app.models import Interests
from app.pipeline import feedback
from app.pipeline.feedback import FeedbackError
from tests.fakes.adapters import make_item
from tests.fakes.world import World
from tests.instrumentation import invariants
from tests.integration.conftest import STORY_EVENT
from tests.integration.conftest import make_event
from tests.integration.conftest import sent_story

_TABLES = ("sources", "threads", "events", "feedback", "preferences")
_PREFERENCES = (FeedbackSignal.MORE_LIKE_THIS, FeedbackSignal.LESS_LIKE_THIS)
_REFUSALS = [
    *((signal, None, None, FeedbackError.INVALID) for signal in _PREFERENCES),
    *((signal, "evt-gone", None, FeedbackError.NOT_FOUND) for signal in _PREFERENCES),
    *((signal, None, "gone", FeedbackError.NOT_FOUND) for signal in _PREFERENCES),
    *(
        (signal, STORY_EVENT, "gone", FeedbackError.NOT_FOUND)
        for signal in _PREFERENCES
    ),
    (FeedbackSignal.MUTE_SOURCE, None, None, FeedbackError.INVALID),
    (FeedbackSignal.MUTE_SOURCE, STORY_EVENT, None, FeedbackError.INVALID),
    (FeedbackSignal.MUTE_SOURCE, None, "gone", FeedbackError.NOT_FOUND),
    (FeedbackSignal.MUTE_SOURCE, "evt-gone", "alpha", FeedbackError.NOT_FOUND),
    (FeedbackSignal.PIN_THREAD, None, None, FeedbackError.INVALID),
    (FeedbackSignal.PIN_THREAD, None, "alpha", FeedbackError.INVALID),
    (FeedbackSignal.PIN_THREAD, "evt-gone", None, FeedbackError.NOT_FOUND),
    (FeedbackSignal.PIN_THREAD, STORY_EVENT, "gone", FeedbackError.NOT_FOUND),
    (FeedbackSignal.PIN_THREAD, "evt-loose", None, FeedbackError.NOT_FOUND),
]


def _feedback(
    world: World, signal: FeedbackSignal, event_id: str | None, source_id: str | None
) -> Feedback:
    return Feedback(
        created_at=world.clock.now(),
        digest_id="d1",
        event_id=event_id,
        item_id=None,
        source_id=source_id,
        signal=signal,
    )


@pytest.mark.requirement("FR7.2b")
@pytest.mark.parametrize(("signal", "event_id", "source_id", "error"), _REFUSALS)
async def test_feedback_with_nothing_to_act_on_is_refused_before_any_write(
    world: World,
    signal: FeedbackSignal,
    event_id: str | None,
    source_id: str | None,
    error: FeedbackError,
) -> None:
    await sent_story(world)
    loose = [make_item("gamma", "loose", published_at=world.clock.now())]
    await make_event(world, "evt-loose", loose)
    before = await invariants.snapshot(world.database, _TABLES)
    writes = world.database.writes

    outcome = await feedback.apply_feedback(
        world.ctx, _feedback(world, signal, event_id, source_id), Interests()
    )

    assert outcome is error
    assert world.database.writes == writes
    assert await invariants.snapshot(world.database, _TABLES) == before


async def test_an_item_cannot_name_a_source_that_is_not_stored(world: World) -> None:
    """So the sources of an event's items always exist when their weights move."""

    item = make_item("nobody", "orphan", published_at=world.clock.now())

    with pytest.raises(sqlite3.IntegrityError):
        await world.ctx.items.insert_new([item], first_seen_at=world.clock.now())


async def test_an_event_cannot_name_a_thread_that_is_not_stored(world: World) -> None:
    """So an event with a thread id always has a thread to pin."""

    item = make_item("alpha", "a", published_at=world.clock.now())
    event = await make_event(world, "evt-a", [item])

    with pytest.raises(sqlite3.IntegrityError):
        await world.ctx.events.update(event.model_copy(update={"thread_id": "gone"}))


def test_every_feedback_error_names_its_service() -> None:
    assert {error.service() for error in FeedbackError} == {"feedback"}
