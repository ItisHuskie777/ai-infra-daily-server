"""A morning of the warm-up in `docs/operations/rollout.md`, sent by the real loops of
two workers. Their clock and that of the database are one, and jump to the next moment
at which somebody has something to do."""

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

from app import settings
from app.adapters.email import BatchFailure
from app.adapters.email import EmailMessage
from app.adapters.email import SentBatch
from app.delivery import digests
from app.delivery import outbox
from app.delivery._common import Timings
from app.delivery.digests import DigestLoop
from app.delivery.enqueue import Enqueuer
from app.delivery.outbox import OutboxLoop
from tests.fakes import warm_up
from tests.fakes.delivery import DeliveryWorld
from tests.fakes.email import RecordingEmail

_TIMINGS = Timings(idle=10)
_LOGIN_EVERY_SECONDS = 60
_LINK_SECONDS = 900


class _Clock:
    """Moves on when all `sleepers` sleep, to the first that wakes up."""

    def __init__(self, world: DeliveryWorld, start: datetime, sleepers: int) -> None:
        self.seconds = 0.0
        self._world = world
        self._start = start
        self._sleepers = sleepers
        self._waking: list[tuple[float, int, asyncio.Event]] = []
        self._numbers = itertools.count()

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


class _TimedEmail(RecordingEmail):
    """Notes when each mail was handed over."""

    __slots__ = ("_clock", "sent_at")

    def __init__(self, clock: _Clock) -> None:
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


@pytest.mark.parametrize("day", warm_up.days()[:3], ids=lambda day: f"day-{day.number}")
async def test_digests_and_login_mails_are_in_time_on_a_new_domain(
    world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch, day: warm_up.Day
) -> None:
    monkeypatch.setattr(settings, "EMAIL_SENDS_PER_SECOND", 32.0)
    monkeypatch.setattr(settings, "EMAIL_REQUESTS_PER_SECOND", 10.0)
    monkeypatch.setattr(settings, "DIGEST_SENDS_PER_SECOND", day.per_second)
    monkeypatch.setattr(settings, "DELIVERY_DAILY_CAP", day.cap)
    monkeypatch.setattr(settings, "DELIVERY_WORKERS", 2)

    for index in range(day.cap):
        await world.add_user(f"user-{index:04}", jitter=index % 60)

    await world.add_edition()
    start = await world.database.now()
    clock = _Clock(world, start, sleepers=5)
    email = _TimedEmail(clock)
    stop = asyncio.Event()

    moved = SimpleNamespace(
        monotonic=lambda: clock.seconds, time=time.time, perf_counter=time.perf_counter
    )

    for module in (digests, outbox):
        monkeypatch.setattr(module, "pause", clock.pause)
        monkeypatch.setattr(module, "time", moved)

    async def others() -> None:
        """The readers who log in, and the step that queues what is due."""

        for minute in range(45):
            await world.add_mail(f"login-{minute * _LOGIN_EVERY_SECONDS}")
            await Enqueuer(world.context()).tick()
            await clock.pause(stop, _LOGIN_EVERY_SECONDS)

        stop.set()

    contexts = [
        world.context(name, email=email, timings=_TIMINGS) for name in ("one", "two")
    ]

    tasks = [
        asyncio.create_task(others()),
        *(asyncio.create_task(DigestLoop(ctx, stop).run()) for ctx in contexts),
        *(asyncio.create_task(OutboxLoop(ctx, stop).run()) for ctx in contexts),
    ]

    await tasks[0]

    for task in tasks[1:]:
        task.cancel()

    await asyncio.gather(*tasks, return_exceptions=True)

    rows = await world.database.fetch_all("SELECT user_id, due_at FROM deliveries")

    sent_at = [email.sent_at[str(row["user_id"])] for row in rows]

    lateness = [
        at - (datetime.fromisoformat(str(row["due_at"])) - start).total_seconds()
        for at, row in zip(sent_at, rows, strict=True)
    ]

    waits = [
        at - int(name.removeprefix("login-"))
        for name, at in email.sent_at.items()
        if name.startswith("login-")
    ]

    assert len(lateness) == day.cap
    assert max(lateness) < 1_200
    # It is spread, and no burst.
    assert max(sent_at) > 1_500
    assert len(waits) == 45
    assert max(waits) < _LINK_SECONDS / 10
