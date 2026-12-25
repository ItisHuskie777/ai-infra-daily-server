"""The records a link in the email leaves: what the owner changed, and the one way a
valid link can fail.

A link changes the interests and the source weights, which change every later
digest. When a digest looks different the operator asks what was clicked, and these
records are the answer, so they are part of the interface
(`tests/contracts/log_records.py`)."""

from datetime import timedelta

import pytest

from app import settings
from app.pipeline import feedback_token
from app.pipeline import links
from app.pipeline.links import LinkError
from tests.fakes.world import World
from tests.instrumentation import logs
from tests.integration.conftest import STORY_EVENT
from tests.integration.conftest import sent_story


def _token(world: World, scope: str) -> str:
    return feedback_token.sign(
        settings.FEEDBACK_SECRET,
        digest_id="d1",
        expires_at=world.clock.now() + timedelta(days=14),
        scope=scope,
    )


async def _follow_feedback(world: World, signal: str) -> str:
    scope = feedback_token.feedback_scope(signal, STORY_EVENT, None, None)

    return await links.apply_feedback_link(
        world.ctx,
        secret=settings.FEEDBACK_SECRET,
        token=_token(world, scope),
        signal=signal,
        event_id=STORY_EVENT,
        source_id=None,
        item_id=None,
    )


@pytest.fixture(autouse=True)
def capture_from_info(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="app")


@pytest.mark.requirement("FR7.2")
async def test_a_link_that_acted_names_the_signal_and_the_event(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    await sent_story(world)

    await _follow_feedback(world, "less_like_this")

    assert logs.interface_record(caplog, "Feedback recorded.") == {
        "signal": "less_like_this",
        "event_id": STORY_EVENT,
    }


@pytest.mark.requirement("FR7.2")
async def test_a_valid_link_that_cannot_be_applied_is_an_error_with_the_reason(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    await sent_story(world, with_thread=False)

    outcome = await _follow_feedback(world, "pin_thread")

    assert outcome is LinkError.FAILED

    assert logs.interface_record(caplog, "Applying feedback failed.") == {
        "error": "not_found"
    }

    assert logs.interface_records(caplog, "Feedback recorded.") == []


@pytest.mark.requirement("FR7.2")
async def test_a_quiz_answer_names_the_digest_the_question_and_the_answer(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    await sent_story(world)

    await links.apply_quiz_link(
        world.ctx,
        secret=settings.FEEDBACK_SECRET,
        token=_token(world, feedback_token.quiz_scope("length", "more")),
        question="length",
        answer="more",
    )

    assert logs.interface_record(caplog, "Quiz answer recorded.") == {
        "digest_id": "d1",
        "question": "length",
        "answer": "more",
    }
