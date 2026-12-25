"""The warnings and errors of the review and summarise stages, as the operator reads
them.

Both stages go on when the model fails: the review keeps the selection and the
summary stage leaves the event out. The log record is then the only place that says
why a digest is shorter or less tidy than usual, so each record is part of the
interface (`tests/contracts/log_records.py`). One test per record triggers it through
the function that logs it and states every field."""

import pytest

from app import settings
from app.adapters.llm import LlmError
from app.models import DigestStyle
from app.models import TechnicalDepth
from app.pipeline import edit
from app.pipeline import summarise
from app.pipeline.summarise import SummariseError
from tests.fakes import llm as fake_llm
from tests.fakes.world import World
from tests.instrumentation import logs
from tests.unit.pipeline.builders import placement
from tests.unit.pipeline.builders import ranked_event
from tests.unit.pipeline.builders import stored_item

pytestmark = pytest.mark.requirement("QA5")


async def test_a_failed_review_says_which_model_error_kept_the_selection(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    placements = [placement(ranked_event(name)) for name in ("a", "b", "c")]
    world.llm.fail(fake_llm.PLAN, LlmError.RATE_LIMITED)

    reviewed = await edit.review(world.ctx, placements, recent_titles=[])

    assert reviewed == placements

    assert logs.interface_record(
        caplog, "Editor review failed; keeping the selection."
    ) == {"error": "rate_limited"}


async def test_a_failed_summary_names_the_event_and_the_model_error(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.llm.fail(fake_llm.SUMMARY, LlmError.UNAUTHORISED)

    summary = await summarise.summarise_event(
        world.ctx,
        placement(ranked_event("story", [stored_item("report")])),
        style=DigestStyle.BALANCED,
        depth=TechnicalDepth.PRACTICAL,
    )

    assert summary is SummariseError.LLM_FAILED

    assert logs.interface_record(caplog, "Event summary failed.") == {
        "event_id": "evt-story",
        "error": "unauthorised",
    }


async def test_takes_that_quote_nothing_in_the_items_are_counted(
    world: World, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three takes, one of them a real quote: the count is of the two that went, and
    the summary keeps the third. The compact layout shows no takes at all, so it is
    switched off to see the one that stays."""

    monkeypatch.setattr(settings, "DIGEST_COMPACT", False)
    report = stored_item("report", text="The model ships next week, they say.")

    world.llm.on(
        fake_llm.SUMMARY,
        fake_llm.always(
            {
                "title": "A headline",
                "summary": "Someone did something.",
                "takes": [
                    {"quote": "ships next month"},
                    {"quote": "ships next week"},
                    {"quote": "never ships"},
                ],
            }
        ),
    )

    summary = await summarise.summarise_event(
        world.ctx,
        placement(ranked_event("story", [report])),
        style=DigestStyle.BALANCED,
        depth=TechnicalDepth.DEEP,
    )

    assert isinstance(summary, summarise.EventSummary)
    assert [take.quote for take in summary.takes] == ["ships next week"]

    assert logs.interface_record(caplog, "Dropped takes not found in input.") == {
        "event_id": "evt-story",
        "dropped": 2,
    }


async def test_a_summary_whose_takes_are_all_quotes_logs_no_dropped_takes(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    report = stored_item("report", text="The model ships next week, they say.")

    world.llm.on(
        fake_llm.SUMMARY,
        fake_llm.always(
            {
                "title": "A headline",
                "summary": "Someone did something.",
                "takes": [{"quote": "ships next week"}],
            }
        ),
    )

    await summarise.summarise_event(
        world.ctx,
        placement(ranked_event("story", [report])),
        style=DigestStyle.BALANCED,
        depth=TechnicalDepth.DEEP,
    )

    assert logs.interface_records(caplog, "Dropped takes not found in input.") == []


async def test_each_event_left_out_of_the_digest_is_named_with_its_reason(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Two events are left out for different reasons, and one is kept. The model
    fails for the event whose prompt holds the marked report; the event without items
    never reaches the model."""

    world.llm.on(
        fake_llm.SUMMARY,
        lambda user: (
            LlmError.NETWORK
            if "Title of doomed" in user
            else {"title": "A headline", "summary": "Someone did something."}
        ),
    )

    placements = [
        placement(ranked_event("kept", [stored_item("fine")])),
        placement(ranked_event("failed", [stored_item("doomed")])),
        placement(ranked_event("empty", [])),
    ]

    events = await summarise.summarise_events(
        world.ctx,
        placements,
        style=DigestStyle.BALANCED,
        depth=TechnicalDepth.PRACTICAL,
    )

    assert [event.placement.event.id for event in events] == ["evt-kept"]

    assert logs.interface_records(caplog, "Event summary failed; event skipped.") == [
        {"event_id": "evt-failed", "error": "llm_failed"},
        {"event_id": "evt-empty", "error": "empty_event"},
    ]

    assert logs.interface_records(caplog, "Event summary failed.") == [
        {"event_id": "evt-failed", "error": "network"}
    ]
