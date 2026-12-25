"""Clustering through a chain, and what a run reports.

Written after mutation analysis of `pipeline/cluster.py`. Two mutants showed cases no
test had. An item joins the event of its nearest placed neighbour, so C can join the
event of A through B although A and C are too far apart; a mutant that forgot B's event
after placing B survived. And an event created in a run was never checked to be
reported as created only."""

import math

import pytest

from app.pipeline import cluster
from tests.fakes.adapters import make_item
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import unit
from tests.fakes.world import World
from tests.integration.conftest import partition
from tests.integration.conftest import store

pytestmark = pytest.mark.requirement("FR3.1")


async def test_an_item_joins_an_event_through_a_neighbour_it_is_close_to(
    world: World,
) -> None:
    """A, B and C lie in one plane 25.8 degrees apart: the cosine is 0.90 between
    neighbours and 0.62 between A and C, under the threshold of 0.72."""

    now = world.clock.now()

    items = [
        make_item("alpha", "a", published_at=now.replace(minute=1)),
        make_item("beta", "b", published_at=now.replace(minute=2)),
        make_item("gamma", "c", published_at=now.replace(minute=3)),
    ]

    step = math.acos(0.9)
    await store(world, items, [unit(0), planted(0.9), planted(math.cos(2 * step))])

    outcome = await cluster.cluster_recent_items(world.ctx)

    assert await partition(world) == {frozenset(item.id for item in items)}
    assert outcome.created == (cluster.event_id_for(items[0].id),)


async def test_an_event_created_in_a_run_is_not_also_reported_as_updated(
    world: World,
) -> None:
    now = world.clock.now()

    items = [
        make_item("alpha", "a", published_at=now.replace(minute=1)),
        make_item("beta", "b", published_at=now.replace(minute=2)),
    ]

    await store(world, items, [unit(0), planted(0.9)])

    outcome = await cluster.cluster_recent_items(world.ctx)

    assert outcome.created == (cluster.event_id_for(items[0].id),)
    assert outcome.updated == ()


async def test_an_event_from_an_earlier_run_that_gains_an_item_is_reported_once(
    world: World,
) -> None:
    now = world.clock.now()
    first = make_item("alpha", "a", published_at=now.replace(minute=1))
    await store(world, [first], [unit(0)])
    await cluster.cluster_recent_items(world.ctx)

    later = [
        make_item("beta", "b", published_at=now.replace(minute=2)),
        make_item("gamma", "c", published_at=now.replace(minute=3)),
    ]

    await store(world, later, [planted(0.9), planted(0.85)])

    outcome = await cluster.cluster_recent_items(world.ctx)

    assert outcome.created == ()
    assert outcome.updated == (cluster.event_id_for(first.id),)
