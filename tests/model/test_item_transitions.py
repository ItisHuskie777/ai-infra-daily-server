"""Tests derived from model M5, the life of one stored item: every transition and every
pair, against the real repositories, the embedding stage and the clustering stage."""

import pytest

from tests.fakes.world import World
from tests.model.drivers import ItemDriver
from tests.model.walking import follow
from tests.models import item
from tests.models import walks
from tests.models.walks import Walk

pytestmark = [
    pytest.mark.requirement("FR2.1"),
    pytest.mark.requirement("FR3.1"),
    pytest.mark.model("item"),
]


@pytest.mark.parametrize(
    "walk", walks.transition_walks(item.MODEL), ids=lambda walk: walk.label
)
async def test_transition(world: World, walk: Walk) -> None:
    await follow(ItemDriver(world), walk)


@pytest.mark.parametrize(
    "walk", walks.transition_pairs(item.MODEL), ids=lambda walk: walk.label
)
async def test_transition_pair(world: World, walk: Walk) -> None:
    await follow(ItemDriver(world), walk)
