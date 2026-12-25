"""Base for the state machines.

Hypothesis calls the rules of a `RuleBasedStateMachine` as ordinary functions, and the
service is asynchronous. Each machine therefore owns one `asyncio.Runner` and passes
every coroutine through `do`. The project style guide forbids hand-made event loops in
the service; this one exists only because of that Hypothesis contract."""

import asyncio
from collections.abc import Coroutine

from hypothesis import settings
from hypothesis.stateful import RuleBasedStateMachine

from tests.fakes.world import World
from tests.fakes.world import build_world
from tests.instrumentation.recorder import RECORDER


def machine_settings(*, fast_examples: int, fast_steps: int) -> settings:
    """The `fast` profile replays a small fixed set of runs on every push; the other
    profiles keep their own numbers."""

    current = settings()

    if current.derandomize:
        return settings(
            current, max_examples=fast_examples, stateful_step_count=fast_steps
        )

    return current


class AsyncMachine(RuleBasedStateMachine):
    name = "machine"

    def __init__(self) -> None:
        super().__init__()
        self._runner = asyncio.Runner()
        self.steps = 0
        self.world: World = self.do(build_world())

    def do[T](self, coroutine: Coroutine[object, object, T]) -> T:
        return self._runner.run(coroutine)

    def teardown(self) -> None:
        RECORDER.count_machine_run(self.name, self.steps)
        self.do(self.world.close())
        self._runner.close()
