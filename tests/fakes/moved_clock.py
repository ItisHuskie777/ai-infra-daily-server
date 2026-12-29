"""One clock for the loops of the workers and the database, which jumps to the next
moment at which somebody has something to do."""

import asyncio
import heapq
import itertools
import time
from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta
from types import SimpleNamespace
from typing import override

import pytest

from app.adapters.email import BatchFailure
from app.adapters.email import EmailMessage
from app.adapters.email import SentBatch
from app.delivery import digests
from app.delivery import outbox
from tests.fakes.delivery import DeliveryWorld
from tests.fakes.email import RecordingEmail


class MovedClock:
    """Moves on when all `sleepers` sleep, to the first that wakes up."""

    def __init__(self, world: DeliveryWorld, start: datetime, sleepers: int) -> None:
        self.seconds = 0.0
        self._world = world
        self._start = start
        self._sleepers = sleepers
        self._waking: list[tuple[float, int, asyncio.Event]] = []
        self._numbers = itertools.count()

    def rule_the_loops(self, monkeypatch: pytest.MonkeyPatch) -> None:
        moved = SimpleNamespace(
            monotonic=lambda: self.seconds,
            time=time.time,
            perf_counter=time.perf_counter,
        )

        for module in (digests, outbox):
            monkeypatch.setattr(module, "pause", self.pause)
            monkeypatch.setattr(module, "time", moved)

    async def pause(self, stop: asyncio.Event, seconds: float) -> None:
        if stop.is_set():
            return

        woken = asyncio.Event()
        # A wait too short for a float to hold would never end.
        at = self.seconds + max(seconds, 0.01)
        heapq.heappush(self._waking, (at, next(self._numbers), woken))

        if len(self._waking) == self._sleepers:
            await self._move()

        await woken.wait()

    async def _move(self) -> None:
        at, _, woken = heapq.heappop(self._waking)
        self.seconds = max(self.seconds, at)
        await self._world.set_time(self._start + timedelta(seconds=self.seconds))
        woken.set()


class TimedEmail(RecordingEmail):
    """Notes when each mail was handed over."""

    __slots__ = ("_clock", "sent_at")

    def __init__(self, clock: MovedClock) -> None:
        super().__init__()
        self._clock = clock
        self.sent_at: dict[str, float] = {}

    @override
    async def send_batch(
        self, messages: Sequence[EmailMessage], *, idempotency_key: str
    ) -> SentBatch | BatchFailure:
        for message in messages:
            self.sent_at[message.to.partition("@")[0]] = self._clock.seconds

        return await super().send_batch(messages, idempotency_key=idempotency_key)
