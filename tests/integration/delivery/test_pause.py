"""A pause that comes while a worker has claimed something and waits for its rate."""

import asyncio
from collections.abc import AsyncGenerator
from collections.abc import Awaitable
from collections.abc import Callable
from contextlib import asynccontextmanager

import pytest

from app import settings
from app.adapters.email import EmailError
from app.delivery import watch
from app.delivery._common import Timings
from app.delivery.digests import DigestLoop
from app.delivery.outbox import OutboxLoop
from app.repositories.email_events import EmailEventRepository
from app.repositories.email_events import EmailEventType
from tests.fakes.delivery import DeliveryWorld
from tests.fakes.delivery import counted
from tests.fakes.moved_clock import MovedClock
from tests.fakes.moved_clock import TimedEmail

type _Pause = Callable[[DeliveryWorld], Awaitable[None]]

_TIMINGS = Timings()
_READERS = 50


async def _by_an_operator(world: DeliveryWorld) -> None:
    await world.pause()


async def _by_itself(world: DeliveryWorld, *, sender: str = "news.example.org") -> None:
    for index in range(5):
        await EmailEventRepository(world.database).add(
            f"bounce-{index}",
            provider_event_id=f"bounce-{index}",
            user_id=None,
            delivery_id=None,
            message_id=f"message-{index}",
            type_=EmailEventType.HARD_BOUNCE,
            mail_sent_at=await world.database.now(),
            sender_domain=sender,
        )

    assert await watch.pause_if_unwelcome(world.context())


@asynccontextmanager
async def _running(
    loop: DigestLoop | OutboxLoop, stop: asyncio.Event
) -> AsyncGenerator[None]:
    task = asyncio.create_task(loop.run())

    try:
        yield
    finally:
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
async def clock(world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch) -> MovedClock:
    """The worker sleeps on it, and the test."""

    clock = MovedClock(world, await world.database.now(), sleepers=2)
    clock.rule_the_loops(monkeypatch)

    return clock


async def _held(world: DeliveryWorld) -> list[tuple[object, object]]:
    rows = await world.database.fetch_all(
        "SELECT DISTINCT claimed_by, attempts FROM deliveries"
    )

    return [(row["claimed_by"], row["attempts"]) for row in rows]


class TestDigests:
    @pytest.mark.parametrize("pause", [_by_an_operator, _by_itself])
    async def test_what_waits_for_the_rate_is_given_back(
        self,
        world: DeliveryWorld,
        monkeypatch: pytest.MonkeyPatch,
        clock: MovedClock,
        pause: _Pause,
    ) -> None:
        # The first batch is full after 90 seconds.
        monkeypatch.setattr(settings, "DIGEST_SENDS_PER_SECOND", _READERS / 90)
        await world.add_users(_READERS)
        await world.add_edition()
        await world.enqueue()
        email = TimedEmail(clock)
        stop = asyncio.Event()
        loop = DigestLoop(world.context(email=email, timings=_TIMINGS), stop)
        before = counted("aid_delivery_deferred_total", reason="breaker_open")

        async with _running(loop, stop):
            await clock.pause(stop, 60)
            waiting = await _held(world)
            await pause(world)
            await clock.pause(stop, 5)
            given_back = await _held(world)
            await clock.pause(stop, 600)
            sent_while_paused = len(email.sent_at)
            await world.pause(is_set=False)
            await clock.pause(stop, 120)

        assert waiting == [("worker", 1)]
        assert given_back == [(None, 0)]
        assert sent_while_paused == 0
        assert counted("aid_delivery_deferred_total", reason="breaker_open") == before
        assert len(email.batches.delivered) == _READERS
        assert len(email.sent_at) == _READERS

    async def test_a_batch_is_not_asked_for_again_during_a_pause(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch, clock: MovedClock
    ) -> None:
        monkeypatch.setattr(settings, "DIGEST_SENDS_PER_SECOND", _READERS / 90)
        await world.add_users(_READERS)
        await world.add_edition()
        await world.enqueue()
        email = TimedEmail(clock)
        email.batches.script(EmailError.TIMEOUT)
        stop = asyncio.Event()
        loop = DigestLoop(world.context(email=email, timings=_TIMINGS), stop)

        async with _running(loop, stop):
            # Asked for after 90 seconds, and again after 180 if nobody pauses.
            await clock.pause(stop, 150)
            asked = len(email.batches.attempts)
            await world.pause()
            await clock.pause(stop, 600)
            asked_while_paused = len(email.batches.attempts) - asked
            (batch,) = await world.batches()
            await world.pause(is_set=False)
            await clock.pause(stop, 120)

        assert (asked, asked_while_paused) == (1, 0)
        assert (batch["state"], batch["attempts"]) == ("sending", 1)
        assert len(email.batches.delivered) == _READERS


class TestAccountMail:
    async def test_confirmations_in_the_hands_of_a_worker_are_dropped_too(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch, clock: MovedClock
    ) -> None:
        # One mail in ten seconds.
        monkeypatch.setattr(settings, "EMAIL_SENDS_PER_SECOND", 1.0)
        monkeypatch.setattr(settings, "TRANSACTIONAL_SHARE", 0.1)

        for index in range(8):
            await world.add_mail(f"new-{index}", kind="confirm")

        await world.add_mail("old-member")
        email = TimedEmail(clock)
        stop = asyncio.Event()
        loop = OutboxLoop(world.context(email=email, timings=_TIMINGS), stop)

        async with _running(loop, stop):
            await clock.pause(stop, 25)
            before = set(email.sent_at)
            await _by_itself(world, sender="mail.example.org")
            await clock.pause(stop, 300)

        assert before == {"new-0", "new-1"}
        assert set(email.sent_at) - before == {"old-member"}
        assert await world.database.fetch_all("SELECT id FROM outbox") == []
