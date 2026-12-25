"""The warnings and errors of the summary stage, as the operator reads them.

The stage leaves an event out when the model fails. The log record is then the only
place that says why an edition is shorter than usual, so each record is part of the
interface (`tests/contracts/log_records.py`)."""

import pytest

from app.adapters.llm import LlmError
from app.pipeline import summarise
from app.pipeline.summarise import SummariseError
from tests.fakes import llm as fake_llm
from tests.fakes.world import World
from tests.instrumentation import logs
from tests.unit.pipeline.builders import placement
from tests.unit.pipeline.builders import ranked_event
from tests.unit.pipeline.builders import stored_item

pytestmark = pytest.mark.requirement("QA5")


async def test_a_failed_summary_names_the_event_and_the_model_error(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.llm.fail(fake_llm.SUMMARY, LlmError.UNAUTHORISED)

    summary = await summarise.summarise_event(
        world.ctx,
        placement(ranked_event("story", [stored_item("report")])),
        max_takes=3,
    )

    assert summary is SummariseError.LLM_FAILED

    assert logs.interface_record(caplog, "Event summary failed.") == {
        "event_id": "evt-story",
        "error": "unauthorised",
    }


async def test_takes_that_quote_nothing_in_the_items_are_counted(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Three takes, one of them a real quote: the count is of the two that went, and
    the summary keeps the third."""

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
        max_takes=3,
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
        max_takes=3,
    )

    assert logs.interface_records(caplog, "Dropped takes not found in input.") == []
