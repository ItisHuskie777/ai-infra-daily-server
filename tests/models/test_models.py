"""Checks of the model tables themselves: a table with a gap or an unreachable state
would make every test derived from it weaker without any test failing."""

import pytest

from tests.models import ALL_MODELS
from tests.models import lease
from tests.models import walks
from tests.models.base import Model

_MODELS = pytest.mark.parametrize("model", ALL_MODELS, ids=lambda model: model.name)


class TestModelTables:
    @_MODELS
    def test_every_state_and_event_pair_is_decided(self, model: Model) -> None:
        assert model.check() == []

    @_MODELS
    def test_every_state_can_be_reached(self, model: Model) -> None:
        assert walks.unreachable_states(model) == []

    @_MODELS
    def test_step_returns_the_listed_transition(self, model: Model) -> None:
        for transition in model.transitions:
            assert model.step(transition.source, transition.event) == transition


class TestWalks:
    @_MODELS
    def test_there_is_one_walk_per_transition(self, model: Model) -> None:
        covered = [walk.steps[0] for walk in walks.transition_walks(model)]

        assert sorted(covered) == sorted(model.transitions)

    @_MODELS
    def test_each_walk_is_a_path_from_the_initial_state(self, model: Model) -> None:
        for walk in [*walks.transition_walks(model), *walks.transition_pairs(model)]:
            state = model.initial

            for transition in walk.transitions:
                assert transition.source == state
                state = transition.target

    @_MODELS
    def test_every_consecutive_pair_has_a_walk(self, model: Model) -> None:
        expected = {
            (first.label, second.label)
            for first in model.transitions
            for second in model.transitions
            if first.target == second.source
        }

        assert walks.pair_labels(model) == expected

    def test_a_prefix_is_a_shortest_path(self) -> None:
        paths = walks.shortest_paths(lease.MODEL)

        assert paths[lease.FREE] == ()

        assert [t.event for t in paths[lease.EXPIRED_B]] == [
            lease.ACQUIRE_B,
            lease.EXPIRE,
        ]
