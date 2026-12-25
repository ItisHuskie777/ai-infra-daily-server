"""State models as data.

A model lists its states, its events and what each event does in each state. The same
table produces the transition tests, is the oracle of the state machines, defines the
coverage report and is the checklist for the review."""

from typing import NamedTuple


class Transition(NamedTuple):
    source: str
    event: str
    target: str
    # What the service must return or show for this step, when the event has a visible
    # result (for example the value `acquire_lease` returns).
    output: str | None = None

    @property
    def label(self) -> str:
        return f"{self.source} --{self.event}--> {self.target}"


class Model:
    """`transitions` holds one entry for every pair of state and event the service can
    meet. A pair missing from it must be named in `excluded` with the reason, so
    nothing is left out by accident; `check` enforces that."""

    __slots__ = ("events", "excluded", "initial", "name", "states", "transitions")

    def __init__(
        self,
        *,
        name: str,
        states: tuple[str, ...],
        events: tuple[str, ...],
        initial: str,
        transitions: tuple[Transition, ...],
        excluded: dict[tuple[str, str], str] | None = None,
    ) -> None:
        self.name = name
        self.states = states
        self.events = events
        self.initial = initial
        self.transitions = transitions
        self.excluded = excluded or {}

    def step(self, state: str, event: str) -> Transition:
        for transition in self.transitions:
            if transition.source == state and transition.event == event:
                return transition

        raise KeyError(f"{self.name}: no transition for {event!r} in state {state!r}")

    def has(self, state: str, event: str) -> bool:
        return any(
            transition.source == state and transition.event == event
            for transition in self.transitions
        )

    def leaving(self, state: str) -> tuple[Transition, ...]:
        return tuple(t for t in self.transitions if t.source == state)

    @property
    def changing(self) -> tuple[Transition, ...]:
        """Transitions that move to a different state."""

        return tuple(t for t in self.transitions if t.source != t.target)

    @property
    def unchanged(self) -> tuple[Transition, ...]:
        """Events the state must absorb: the service has to leave things as they are."""

        return tuple(t for t in self.transitions if t.source == t.target)

    def check(self) -> list[str]:
        """Problems with the table itself; an empty list means it is well formed."""

        problems: list[str] = []
        seen: set[tuple[str, str]] = set()

        if self.initial not in self.states:
            problems.append(f"initial state {self.initial!r} is not a state")

        for transition in self.transitions:
            key = (transition.source, transition.event)

            if key in seen:
                problems.append(f"two transitions for {key}")

            seen.add(key)

            if transition.source not in self.states:
                problems.append(f"unknown source state in {transition.label}")

            if transition.target not in self.states:
                problems.append(f"unknown target state in {transition.label}")

            if transition.event not in self.events:
                problems.append(f"unknown event in {transition.label}")

        for state in self.states:
            for event in self.events:
                listed = (state, event) in seen
                excluded = (state, event) in self.excluded

                if listed == excluded:
                    problems.append(
                        f"({state}, {event}) must be either a transition or excluded"
                    )

        return problems
