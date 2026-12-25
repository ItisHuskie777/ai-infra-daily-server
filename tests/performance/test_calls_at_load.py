"""QA4a at the stated load of QA1: 60 sources and 2,040 items, three sources to a
story, so 680 events. The counts of one run are compared with the bound and written
to the file named by `COST_FILE`. A month is thirty such runs, since one run a day
gets past the schedule; what that means in money depends on a price per call that
is not in this repository."""

import json
import os
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path

import pytest

from app.models import DigestStyle
from app.models import RunStatus
from tests.fakes.world import build_world
from tests.instrumentation import cost
from tests.instrumentation.cost import Calls
from tests.instrumentation.cost import Meter

pytestmark = [pytest.mark.requirement("QA4a"), pytest.mark.slow]

_SOURCES = 60
_ITEMS_PER_SOURCE = 34
_EVENTS = _SOURCES // 3 * _ITEMS_PER_SOURCE


def _write_if_requested(first: Calls, second: Calls, allowed: Calls) -> None:
    target = os.environ.get("COST_FILE", "")

    if target == "":
        return

    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)

    path.write_text(
        json.dumps(
            {
                "sources": _SOURCES,
                "items": _SOURCES * _ITEMS_PER_SOURCE,
                "events": _EVENTS,
                "first_run": asdict(first),
                "second_run_same_day": asdict(second),
                "bound": asdict(allowed),
                "model_calls": first.model,
                "model_calls_bound": allowed.model,
            },
            indent=1,
        ),
        encoding="utf-8",
    )


async def test_the_calls_of_a_run_at_the_stated_load_are_within_the_bound() -> None:
    names = [f"source-{index:03d}" for index in range(_SOURCES)]
    world = await build_world(sources=names)

    for index, name in enumerate(names):
        for story in range(_ITEMS_PER_SOURCE):
            world.new_items(name, 1, story=f"story-{index // 3}-{story}")

    meter = Meter(world)
    outcome = await world.run()
    first = meter.since_mark()
    world.clock.advance(timedelta(hours=1))
    meter.mark()
    await world.run()
    second = meter.since_mark()
    await world.close()

    allowed = cost.bound(
        fresh_events=_EVENTS,
        new_items=_SOURCES * _ITEMS_PER_SOURCE,
        traced_entries=0,
        sources=_SOURCES,
        style=DigestStyle.BALANCED,
    )

    _write_if_requested(first, second, allowed)

    assert outcome.status is RunStatus.SENT

    # Every story of the generated load falls in one category, so 15 of the 105
    # summaries the bound allows for seven categories are made.
    assert first == Calls(
        rank=46, review=1, summary=15, embeddings=41, emails=1, fetches=_SOURCES
    )

    assert first.within(allowed)
    assert (allowed.rank, allowed.review, allowed.summary) == (46, 1, 105)
    assert second == Calls()
