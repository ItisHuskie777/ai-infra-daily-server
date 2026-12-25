"""Linking several events in one run.

Written after mutation analysis of `pipeline/threads.py`. Every earlier test linked one
event at a time, so the state kept between events of one call was never used twice:
two events joining the same thread, and an event choosing between two threads."""

import math
from datetime import UTC
from datetime import timedelta

import pytest

from app.pipeline import threads
from app.result import is_error
from tests.fakes.adapters import make_item
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import unit
from tests.fakes.world import World
from tests.integration.conftest import make_event
from tests.integration.conftest import store

pytestmark = pytest.mark.requirement("FR4.1")


async def _event(world: World, name: str, cosine: float, *, other: int = 1) -> str:
    """An event of one item whose vector has the given cosine with axis 0."""

    event_id = f"evt-{name:0>32}"
    item = make_item("alpha", name, published_at=world.clock.now())
    await make_event(world, event_id, [item], title=f"Story {name}")
    vector = unit(0) if cosine == 1.0 else planted(cosine, other=other)
    await store(world, [item], [vector])

    return event_id


async def _thread_of(world: World, event_id: str) -> str | None:
    found = await world.ctx.events.find_by_id(event_id)
    assert not is_error(found)

    return found.thread_id


async def test_two_events_of_one_story_in_one_run_join_the_same_thread(
    world: World,
) -> None:
    first = await _event(world, "a1", 1.0)
    await threads.link_events(world.ctx, [first], zone=UTC)
    world.clock.advance(timedelta(days=1))
    second = await _event(world, "a2", 0.9)
    third = await _event(world, "a3", 0.85)

    linked = await threads.link_events(world.ctx, [second, third], zone=UTC)

    thread_id = await _thread_of(world, first)
    assert thread_id is not None
    assert await _thread_of(world, second) == thread_id
    assert await _thread_of(world, third) == thread_id
    assert linked == 2
    thread = await world.ctx.threads.find_by_id(thread_id)
    assert not is_error(thread)
    assert thread.day_count == 2


async def test_an_event_joins_the_more_similar_of_two_threads(world: World) -> None:
    """Two stories 60 degrees apart, so neither is a continuation of the other. The
    new event lies between them, 40 degrees from the first (cosine 0.77) and 20 from
    the second (cosine 0.94): both clear the threshold of 0.72."""

    second_story = await _event(world, "b2", 0.5)
    await threads.link_events(world.ctx, [second_story], zone=UTC)
    world.clock.advance(timedelta(hours=1))
    # Linked last, so it is the thread compared first: the weaker match comes first.
    first_story = await _event(world, "b1", 1.0)
    await threads.link_events(world.ctx, [first_story], zone=UTC)
    assert await _thread_of(world, first_story) != await _thread_of(world, second_story)

    world.clock.advance(timedelta(hours=1))
    new = await _event(world, "b3", math.cos(math.radians(40)))
    await threads.link_events(world.ctx, [new], zone=UTC)

    assert await _thread_of(world, new) == await _thread_of(world, second_story)
