"""FR3.1 on a whole run: items that report one story become one event, and the digest
that is stored lists that event once with every item and source behind it.

The integration tests check the clustering stage on its own. These tests check that
the grouping survives the stages after it, up to the digest the owner is sent."""

import json
from datetime import timedelta

import pytest

from app import settings
from app.models import RunStatus
from tests.fakes.world import World

pytestmark = pytest.mark.requirement("FR3.1")


async def _events_of_the_digest(world: World) -> list[set[str]]:
    """The item ids of each event placed in the stored digest."""

    rows = await world.database.fetch_all("SELECT item_ids_json FROM digest_events")

    return [set(json.loads(str(row["item_ids_json"]))) for row in rows]


async def test_one_story_from_two_sources_is_one_event_in_the_digest(
    world: World,
) -> None:
    await world.add_source("gamma")

    shared = [
        *world.new_items("alpha", 1, story="shared-story"),
        *world.new_items("beta", 1, story="shared-story"),
    ]

    alone = world.new_items("gamma", 1)

    outcome = await world.run()

    assert outcome.status is RunStatus.SENT
    events = await _events_of_the_digest(world)
    assert {item.id for item in shared} in events
    assert {alone[0].id} in events
    assert len(events) == 2

    sources = await world.database.fetch_all(
        "SELECT DISTINCT i.source_id AS source FROM items i WHERE i.event_id = "
        "(SELECT event_id FROM items WHERE id = ?)",
        (shared[0].id,),
    )

    assert {str(row["source"]) for row in sources} == {"alpha", "beta"}


async def test_an_item_older_than_the_window_does_not_join_the_event(
    world: World,
) -> None:
    """The window is rolling: a report of the same story from before the window is
    not grouped with today's."""

    old = world.new_items(
        "alpha",
        1,
        story="shared-story",
        age=timedelta(hours=settings.EVENT_WINDOW_HOURS + 1),
    )

    fresh = world.new_items("beta", 1, story="shared-story")

    outcome = await world.run()

    assert outcome.status is RunStatus.SENT
    events = await _events_of_the_digest(world)
    assert {fresh[0].id} in events
    assert all(old[0].id not in members for members in events)
