"""A whole run under sampled schedules (S4).

`tests/integration/test_schedules.py` runs every order at one place at a time. A
whole run has too many orders to list: five fetches, two ranking batches, the
lookups of two originals and some twenty summaries multiply. So the run is
sampled. Each seed is one schedule: at every moment of rest a seeded generator picks
which waiting call answers next. Every fake waits at the gate and so does every
database call, which makes each `await` of the run a point of choice.

The run is one where the order could matter: a story that two sources carry under
one address, a failing source, more events than one ranking batch holds, and two
Chinese articles that are translations of one page.

Compared across schedules are the outcome of the run, every row of every table in
the order it was stored, and the email. Nothing is left out or rewritten: the run and
the digest get their ids outside the concurrent parts, and the fake clock stands
still, so no value depends on the schedule unless the service lets it."""

import re

import pytest

from app.models import ItemKind
from app.models import RunStatus
from app.result import is_error
from app.sources import normalise
from app.sources._common import FetchError
from tests.fakes.adapters import make_item
from tests.fakes.gate import Explicit
from tests.fakes.gate import Gate
from tests.fakes.gate import run_schedule
from tests.fakes.gate import sample
from tests.fakes.llm import SCORE_SHEET
from tests.fakes.llm import VERDICT
from tests.fakes.llm import Reply
from tests.fakes.llm import always
from tests.fakes.world import build_world
from tests.instrumentation import schedules
from tests.instrumentation.schedules import Observation

pytestmark = pytest.mark.requirement("S4")

_SOURCES = ("alpha", "beta", "gamma", "delta", "epsilon")
_WIRE_STORY = "https://wire.example.org/the-story"
_ORIGINAL = "https://lab.example.com/blog/new-model"
_ORIGINAL_PAGE = (
    "<html><head><title>We release a new model</title></head><body><article>"
    + "<p>Today the lab releases a model that is faster than the last one.</p>" * 4
    + "</article></body></html>"
)
# The articles are Chinese on purpose, punctuation included.
_ZH_TEXT = "这家实验室今天发布了一个新的模型，速度比上一代更快。" * 6  # noqa: RUF001
_EVENT = re.compile(r"^Event (evt-[0-9a-f]+): (.*)$", re.MULTILINE)
_TOPICS = ("models", "agents", "hardware")
_SAMPLE = 500
_ALWAYS = 20


def _scores(user: str) -> Reply:
    """One of five scores and one of three topics from the id of the event, so that
    many events tie and the digest has three sections with room for every event.
    The two translations go to the same section."""

    return {
        "scores": [
            {
                "event_id": event_id,
                "relevance": 0.5 + int(event_id[-1], 16) % 5 / 10,
                "rationale": f"because {event_id[-2:]}",
                "topics": [
                    "models"
                    if "实验室" in title
                    else _TOPICS[int(event_id[-2], 16) % len(_TOPICS)]
                ],
            }
            for event_id, title in _EVENT.findall(user)
        ]
    }


async def _a_run(gate: Gate) -> Observation:
    world = await build_world(sources=_SOURCES, gate=gate)

    # Fifteen stories from one source each and four that two sources carry.
    for source in ("alpha", "beta", "gamma"):
        world.new_items(source, 5)

    for story in range(4):
        world.new_items("alpha", 1, story=f"shared-{story}")
        world.new_items("epsilon", 1, story=f"shared-{story}")

    # One address in two feeds: the item is stored once, as the first source has it.
    for source in ("beta", "gamma"):
        copy = normalise.build_item(
            source_id=source,
            kind=ItemKind.MEDIA,
            url=_WIRE_STORY,
            title=f"The story as {source} tells it",
            text="[story:wire] " + "A report that two feeds carry. " * 8,
            published_at=world.clock.now(),
        )

        assert not is_error(copy)
        world.adapter.add(source, [copy])

    world.adapter.fail("delta", FetchError.RATE_LIMITED)

    # Two translations of one page, from two sources, as two events.
    for number, source in enumerate(("gamma", "epsilon")):
        article = make_item(
            source,
            f"zh-{number}",
            title=f"实验室发布新模型 {number}",
            text=f"[story:zh-{number}] {_ZH_TEXT}",
            published_at=world.clock.now(),
        )

        world.adapter.add(source, [article])

        world.http.serve(
            article.url,
            f"<html><body><article><p>{_ZH_TEXT}</p>"
            f'<p><a href="{_ORIGINAL}">原文</a></p></article></body></html>',
        )

    world.http.serve(_ORIGINAL, _ORIGINAL_PAGE)
    world.llm.on(VERDICT, always({"original": 0}))
    world.llm.on(SCORE_SHEET, _scores)

    with gate.holding(database=True):
        outcome = await world.run()

    observation = {
        "outcome": outcome.model_dump(mode="json"),
        "emails": [message.model_dump() for message in world.email.delivered],
        "verdicts": len(world.llm.calls_for(VERDICT)),
        **await schedules.stored(world.ctx.database, in_order_of_storing=True),
    }

    await world.close()

    return observation


def _sampled(seeds: range) -> None:
    runs = list(sample(_a_run, seeds))

    assert schedules.differences(runs) == []
    # The sample is of different schedules, not of one schedule many times.
    assert len({run.choices for run in runs}) == len(runs)


def test_the_run_under_test_sends_a_digest_and_traces_both_translations() -> None:
    """The comparison below would hold trivially for a run that stops early."""

    run = run_schedule(_a_run, Explicit())
    outcome = run.result["outcome"]
    emails = run.result["emails"]
    assert isinstance(outcome, dict)
    assert isinstance(emails, list)

    assert outcome["status"] == RunStatus.SENT
    assert len(emails) == 1
    assert run.result["verdicts"] == 2
    assert _ORIGINAL in emails[0]["html"]
    assert "Source delta" in emails[0]["html"]
    assert max(run.widths) >= 5


def test_a_run_stores_and_sends_the_same_under_twenty_schedules() -> None:
    _sampled(range(_ALWAYS))


@pytest.mark.slow
@schedules.long_exploration
def test_a_run_stores_and_sends_the_same_under_500_schedules() -> None:
    _sampled(range(_SAMPLE))
