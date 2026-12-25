"""Event sequences derived from a model: a shortest way into every state, one walk per
transition and one walk per pair of consecutive transitions (1-switch coverage)."""

from collections import deque
from typing import NamedTuple

from tests.models.base import Model
from tests.models.base import Transition


class Walk(NamedTuple):
    """`prefix` reaches the source state of the first transition under test; `steps`
    are the transitions the walk is there to cover."""

    prefix: tuple[Transition, ...]
    steps: tuple[Transition, ...]

    @property
    def transitions(self) -> tuple[Transition, ...]:
        return (*self.prefix, *self.steps)

    @property
    def label(self) -> str:
        first = self.steps[0]

        return first.source + "".join(
            f" --{step.event}--> {step.target}" for step in self.steps
        )


def shortest_paths(model: Model) -> dict[str, tuple[Transition, ...]]:
    """Breadth-first search from the initial state. A state missing from the result
    cannot be reached, which is a fault in the model."""

    paths: dict[str, tuple[Transition, ...]] = {model.initial: ()}
    queue = deque([model.initial])

    while queue:
        state = queue.popleft()

        for transition in model.leaving(state):
            if transition.target not in paths:
                paths[transition.target] = (*paths[state], transition)
                queue.append(transition.target)

    return paths


def unreachable_states(model: Model) -> list[str]:
    reached = shortest_paths(model)

    return [state for state in model.states if state not in reached]


def transition_walks(model: Model) -> list[Walk]:
    """One walk per transition: all-transitions coverage."""

    paths = shortest_paths(model)

    return [
        Walk(prefix=paths[transition.source], steps=(transition,))
        for transition in model.transitions
        if transition.source in paths
    ]


def transition_pairs(model: Model) -> list[Walk]:
    """One walk per pair of transitions where the second starts in the state the first
    ends in: all-transition-pairs coverage."""

    paths = shortest_paths(model)

    return [
        Walk(prefix=paths[first.source], steps=(first, second))
        for first in model.transitions
        if first.source in paths
        for second in model.leaving(first.target)
    ]


def pair_labels(model: Model) -> set[tuple[str, str]]:
    return {
        (walk.steps[0].label, walk.steps[1].label) for walk in transition_pairs(model)
    }
