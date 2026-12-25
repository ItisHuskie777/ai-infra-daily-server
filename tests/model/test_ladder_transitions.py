"""Tests derived from model M7, the three preference ladders: every transition and
every pair, through `quiz.resolve_answer`. The pairs show that a ladder comes back
from its end stop: "more" at the top followed by "less" moves one rung down."""

import pytest

from tests.model.drivers import LadderDriver
from tests.model.walking import follow
from tests.models import ladders
from tests.models import walks
from tests.models.base import Model
from tests.models.walks import Walk

_LADDERS = (ladders.STYLE, ladders.DEPTH, ladders.TOPIC_WEIGHT)
_WALKS = [
    pytest.param(model, walk, id=f"{model.name}: {walk.label}")
    for model in _LADDERS
    for walk in [*walks.transition_walks(model), *walks.transition_pairs(model)]
]


@pytest.mark.model("ladders")
@pytest.mark.parametrize(("model", "walk"), _WALKS)
async def test_walk(model: Model, walk: Walk) -> None:
    await follow(LadderDriver(model), walk)
