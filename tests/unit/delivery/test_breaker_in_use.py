"""How fast two workers send while the provider has faults, in a model with the real
breaker and the real budgets on a clock of its own. The faults and the figures are those
of the load test: 45 digests per second are allowed, 17 fit into a request, and an
answer takes a quarter of a second."""

import heapq
import itertools
import math
import random
from collections.abc import Callable
from collections.abc import Generator
from dataclasses import dataclass
from dataclasses import field

import pytest

from app.delivery import pace

type _Script = Generator[float]

_WORKERS = 2
_IN_FLIGHT = 4
_PER_REQUEST = 17
_READERS = 50_000
_ANSWER = 0.25
_NO_ANSWER = 60.0
_POLL = 0.05
_LONGEST = 20_000.0


@dataclass
class _Faults:
    errors: float = 0
    throttles: float = 0
    lost_answers: float = 0
    # The provider answers every request in this time with an error.
    outage: tuple[float, float] = (math.inf, math.inf)


@dataclass
class _Model:
    faults: _Faults
    chance: random.Random
    now: float = 0
    left: int = _READERS
    sent: int = 0
    asked_at: list[float] = field(default_factory=list)
    accepted: set[int] = field(default_factory=set)
    repeats: list[tuple[float, int, int]] = field(default_factory=list)
    scripts: list[tuple[float, int, _Script]] = field(default_factory=list)
    numbers: Callable[[], int] = field(
        default_factory=lambda: itertools.count().__next__
    )

    def start(self, at: float, script: _Script) -> None:
        heapq.heappush(self.scripts, (at, self.numbers(), script))

    def run(self) -> None:
        for number in range(_WORKERS):
            self.start(number / 2, _Worker(self).script())

        while self.sent < _READERS and self.now < _LONGEST:
            self.now, _, script = heapq.heappop(self.scripts)
            again_at = next(script, None)

            if again_at is not None:
                self.start(again_at, script)

    @property
    def per_second(self) -> float:
        return self.sent / self.now


class _Worker:
    def __init__(self, model: _Model) -> None:
        self._model = model
        self._breaker = pace.Breaker()
        self._messages = pace.SendBudget(per_second=22.5, capacity=100, now=0)
        self._requests = pace.request_budget(per_second=10, workers=_WORKERS, now=0)
        self._under_way: dict[int, float] = {}

    def script(self) -> _Script:
        model = self._model

        while True:
            is_repeat = bool(model.repeats) and model.repeats[0][0] <= model.now
            size = model.repeats[0][2] if is_repeat else min(_PER_REQUEST, model.left)

            if size == 0 or not self._may_ask(size):
                yield model.now + _POLL

                continue

            if is_repeat:
                _, batch, _ = heapq.heappop(model.repeats)
            else:
                batch = model.numbers()
                model.left -= size

            self._messages.take(size, now=model.now)
            self._requests.take(1, now=model.now)
            self._under_way[batch] = model.now
            model.asked_at.append(model.now)
            model.start(model.now, self._request(batch, size))

    def _may_ask(self, size: int) -> bool:
        now = self._model.now

        if self._breaker.is_probing:
            probes = [at for at in self._under_way.values() if not self._is_old(at)]
            has_room = len(probes) == 0
        else:
            has_room = len(self._under_way) < _IN_FLIGHT

        return (
            has_room
            and not self._breaker.is_open(now=now)
            and self._messages.seconds_until(size, now=now) == 0
            and self._requests.seconds_until(1, now=now) == 0
        )

    def _is_old(self, asked_at: float) -> bool:
        return self._breaker.is_older(asked_at)

    def _request(self, batch: int, size: int) -> _Script:
        model = self._model
        faults = model.faults
        asked_at = model.now
        draw = model.chance.random()
        is_away = faults.outage[0] <= asked_at < faults.outage[1]
        is_error = is_away or draw < faults.errors
        is_throttled = not is_error and draw < faults.errors + faults.throttles

        is_lost = (
            not is_error
            and not is_throttled
            and draw > 1 - faults.lost_answers
            and batch not in model.accepted
        )

        yield asked_at + (_NO_ANSWER if is_lost else _ANSWER)

        del self._under_way[batch]

        if is_lost or (is_error and not is_away and draw < faults.errors / 2):
            model.accepted.add(batch)

        if is_error or is_lost:
            wait = self._breaker.failed(now=model.now, asked_at=asked_at)
        elif is_throttled:
            wait = self._breaker.throttled(now=model.now, asked_at=asked_at, wait=1)
        else:
            self._breaker.accepted()
            model.sent += size

            return

        heapq.heappush(model.repeats, (model.now + wait, batch, size))


def _run(faults: _Faults, *, seed: int = 0) -> _Model:
    model = _Model(faults, random.Random(seed))
    model.run()

    return model


@pytest.mark.parametrize(
    ("faults", "at_least"),
    [
        (_Faults(), 44),
        (_Faults(errors=0.05), 40),
        (_Faults(throttles=0.02), 42),
        (_Faults(lost_answers=0.01), 40),
        (_Faults(errors=0.05, throttles=0.02, lost_answers=0.01), 37),
    ],
    ids=["none", "errors", "throttles", "lost-answers", "all"],
)
def test_single_faults_cost_little_of_the_speed(
    faults: _Faults, at_least: float
) -> None:
    speeds = [_run(faults, seed=seed).per_second for seed in range(3)]

    assert min(speeds) >= at_least


def test_an_outage_is_not_hammered_and_its_end_is_noticed() -> None:
    start, end = 120.0, 1_920.0

    model = _run(_Faults(outage=(start, end)))

    during = [at for at in model.asked_at if start <= at < end]
    first_minute = [at for at in during if at < start + 60]
    after = [at for at in model.asked_at if at >= end]
    # Half an hour at the usual speed would be 4,700 requests.
    assert len(during) <= 40
    assert len(first_minute) <= 20
    assert after[0] - end <= 300
    assert model.sent >= _READERS
