"""State machine for two sources (model M6, requirements FR1.4 and FR7.2).

The rules are the events of the model, applied to either source in any order. The
model table predicts the state after every step, a formula predicts the weight, and
the source the rule did not name must not change."""

import pytest
from hypothesis import strategies as st
from hypothesis.stateful import invariant
from hypothesis.stateful import rule

from app import settings
from app.models import SOURCE_WEIGHT_MAX
from app.models import SOURCE_WEIGHT_MIN
from tests.instrumentation import invariants
from tests.instrumentation.recorder import RECORDER
from tests.model.drivers import SourceDriver
from tests.models import source
from tests.stateful.runner import AsyncMachine
from tests.stateful.runner import machine_settings

_SOURCES = ("alpha", "beta")
_STEPS = {
    source.MORE: settings.SOURCE_WEIGHT_STEP_UP,
    source.LESS: -settings.SOURCE_WEIGHT_STEP_DOWN,
}


def _expected_weight(weight: float, event: str) -> float:
    moved = round(weight + _STEPS.get(event, 0.0), 3)

    return min(SOURCE_WEIGHT_MAX, max(SOURCE_WEIGHT_MIN, moved))


class SourceMachine(AsyncMachine):
    name = "source"

    def __init__(self) -> None:
        super().__init__()
        self.drivers = {name: SourceDriver(self.world, name) for name in _SOURCES}
        self.states = dict.fromkeys(_SOURCES, source.MODEL.initial)
        self.weights = dict.fromkeys(_SOURCES, 1.0)

        for name in _SOURCES:
            RECORDER.start(source.MODEL.name, (id(self), name))

    @rule(name=st.sampled_from(_SOURCES), event=st.sampled_from(source.MODEL.events))
    def act(self, name: str, event: str) -> None:
        self.steps += 1
        step = source.MODEL.step(self.states[name], event)

        self.do(self.drivers[name].apply(event))

        self.states[name] = step.target
        self.weights[name] = _expected_weight(self.weights[name], event)
        # A step counts as covered only once the service is seen in the target state.
        assert self.do(self.drivers[name].state()) == step.target
        RECORDER.record(source.MODEL.name, step, (id(self), name))

    @invariant()
    def every_source_is_where_the_model_says(self) -> None:
        for name, driver in self.drivers.items():
            assert self.do(driver.state()) == self.states[name]
            assert self.do(driver.weight()) == pytest.approx(self.weights[name])

    @invariant()
    def every_weight_is_in_range(self) -> None:
        assert self.do(invariants.weights_out_of_range(self.world.ctx)) == []


SourceMachine.TestCase.settings = machine_settings(fast_examples=30, fast_steps=20)


@pytest.mark.requirement("FR1.4")
@pytest.mark.requirement("FR7.2")
@pytest.mark.model("source")
class TestSourceMachine(SourceMachine.TestCase):  # type: ignore[misc, name-defined]
    pass
