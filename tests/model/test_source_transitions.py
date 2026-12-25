"""Tests derived from model M6, what the owner can do to a source: every transition and
every pair, through the feedback code, the repository and the preference edits of the
command line."""

import pytest

from tests.fakes.world import World
from tests.model.drivers import SourceDriver
from tests.model.walking import follow
from tests.models import source
from tests.models import walks
from tests.models.walks import Walk

pytestmark = [
    pytest.mark.requirement("FR1.4"),
    pytest.mark.requirement("FR7.2"),
    pytest.mark.model("source"),
]


@pytest.mark.parametrize(
    "walk", walks.transition_walks(source.MODEL), ids=lambda walk: walk.label
)
async def test_transition(world: World, walk: Walk) -> None:
    await follow(SourceDriver(world), walk)


@pytest.mark.parametrize(
    "walk", walks.transition_pairs(source.MODEL), ids=lambda walk: walk.label
)
async def test_transition_pair(world: World, walk: Walk) -> None:
    await follow(SourceDriver(world), walk)
