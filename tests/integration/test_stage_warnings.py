"""The warnings of the rank, originals and feedback stages, as the operator reads
them.

Ranking and tracing fall back when the model fails or leaves something out, and the
run goes on. The log record is the only place that says a fallback was used, so each
record is part of the interface (`tests/contracts/log_records.py`). One test per
record triggers it over a real database and states every field."""

import pytest

from app.adapters.llm import LlmError
from app.models import EventWithItems
from app.models import Interests
from app.models import Language
from app.pipeline import originals
from app.pipeline import rank
from app.result import is_error
from tests.fakes.adapters import make_item
from tests.fakes.llm import SCORE_SHEET
from tests.fakes.llm import VERDICT
from tests.fakes.world import World
from tests.instrumentation import logs
from tests.integration.conftest import make_event
from tests.integration.conftest import placement_for

_LONG = "Body text long enough to count as a real report. " * 6
_ORIGINAL_URL = "https://lab.example.com/blog/new-model"
_ORIGINAL_PAGE = (
    "<html><head><title>We release a new model</title></head><body><article>"
    + "<p>Today the lab releases a model that is faster than the last one.</p>" * 4
    + "</article></body></html>"
)
# The article is Chinese on purpose, punctuation included.
_ZH_TEXT = "这家实验室今天发布了一个新的模型，速度比上一代更快。" * 6  # noqa: RUF001


async def _events(world: World, count: int) -> list[EventWithItems]:
    events: list[EventWithItems] = []

    for index in range(count):
        event_id = f"evt-{index:032x}"

        item = make_item(
            "alpha", f"p{index}", text=_LONG, published_at=world.clock.now()
        )

        await make_event(world, event_id, [item])
        found = await world.ctx.events.find_by_id(event_id)
        assert not is_error(found)
        events.append(found)

    return events


async def _rank(world: World, events: list[EventWithItems]) -> list[rank.RankedEvent]:
    return await rank.rank_events(
        world.ctx, Interests(), await world.ctx.sources.list_all(), events
    )


@pytest.mark.requirement("QA5")
async def test_a_failed_ranking_batch_says_the_error_and_how_many_events_it_held(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    events = await _events(world, 3)
    world.llm.fail(SCORE_SHEET, LlmError.RATE_LIMITED)

    ranked = await _rank(world, events)

    assert all(event.rationale.startswith("Heuristic score") for event in ranked)

    assert logs.interface_record(
        caplog, "Relevance scoring failed; falling back to heuristic scores."
    ) == {"error": "rate_limited", "events": 3}


@pytest.mark.requirement("QA5")
async def test_each_event_the_ranking_reply_leaves_out_is_named(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    events = await _events(world, 4)
    scored = events[2].id

    world.llm.on(
        SCORE_SHEET,
        lambda _user: {
            "scores": [
                {
                    "event_id": scored,
                    "relevance": 0.8,
                    "rationale": "scripted",
                    "topics": ["models"],
                }
            ]
        },
    )

    ranked = {event.id: event for event in await _rank(world, events)}

    assert ranked[scored].rationale == "scripted"

    assert logs.interface_records(
        caplog, "Model returned no score for event; using the heuristic score."
    ) == [{"event_id": event.id} for event in events if event.id != scored]


async def test_an_event_whose_thread_is_gone_is_ranked_without_it_and_the_thread_named(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """The schema forbids an event row that names a missing thread, so the event is
    changed after it was read, as if the thread had been removed in between."""

    stored, other = await _events(world, 2)
    orphan = stored.model_copy(update={"thread_id": "thr-gone"})

    ranked = {event.id: event for event in await _rank(world, [orphan, other])}

    assert ranked[orphan.id].thread is None
    assert ranked[orphan.id].thread_id == "thr-gone"

    assert logs.interface_record(caplog, "Event refers to a missing thread.") == {
        "thread_id": "thr-gone"
    }


@pytest.mark.requirement("QA5")
async def test_a_failed_trace_says_the_model_error_and_keeps_the_article(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    article = make_item(
        "alpha",
        "zh-1",
        title="实验室发布新模型",
        text=_ZH_TEXT,
        published_at=world.clock.now(),
    )

    assert article.language is Language.ZH
    await make_event(world, "evt-0a", [article])
    placement = await placement_for(world, "evt-0a")

    world.http.serve(
        article.url,
        f"<html><body><article><p>{_ZH_TEXT}</p>"
        f'<p><a href="{_ORIGINAL_URL}">原文</a></p></article></body></html>',
    )

    world.http.serve(_ORIGINAL_URL, _ORIGINAL_PAGE)
    world.llm.fail(VERDICT, LlmError.UNAUTHORISED)

    traced = await originals.attach_originals(world.ctx, [placement])

    assert traced == [placement]
    assert len(world.llm.calls_for(VERDICT)) == 1

    assert logs.interface_record(caplog, "Tracing an original failed.") == {
        "error": "unauthorised"
    }
