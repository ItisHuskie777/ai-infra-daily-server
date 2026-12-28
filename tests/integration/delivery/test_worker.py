import asyncio
import time

import pytest

from app import metrics
from app.delivery import worker
from app.delivery.digests import DigestLoop
from app.delivery.enqueue import Enqueuer
from tests.fakes.delivery import DeliveryWorld
from tests.instrumentation import logs


async def test_a_worker_does_all_its_work_until_it_is_told_to_stop(
    world: DeliveryWorld,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Also after a tick that failed."""

    await world.add_user("ann")
    await world.add_mail("login")
    await world.add_edition()
    started = time.time()
    real = Enqueuer.tick
    ticks = 0

    async def failing_once(self: Enqueuer) -> int:
        nonlocal ticks
        ticks += 1

        return 1 // 0 if ticks == 1 else await real(self)

    monkeypatch.setattr(Enqueuer, "tick", failing_once)
    monkeypatch.setattr(metrics.LAST_ENQUEUE_TIMESTAMP, "_last", 0.0)
    stop = asyncio.Event()

    async def stop_when_sent() -> None:
        while world.recipients != ["ann", "login"]:  # noqa: ASYNC110
            # smell: the loops of the worker run at the same time as this one.
            await asyncio.sleep(0.02)

        stop.set()

    async with asyncio.timeout(30):
        await asyncio.gather(worker.work(world.context(), stop), stop_when_sent())

    assert (await world.delivery("ann"))["state"] == "sent"
    assert metrics.LAST_ENQUEUE_TIMESTAMP.last_set >= started
    logs.interface_record(caplog, "Queueing the digests failed; trying again.")


async def test_a_failure_of_the_enqueuer_shows_in_the_time_of_its_last_success(
    world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop = asyncio.Event()
    ticks = 0

    async def failing(_: Enqueuer) -> int:
        nonlocal ticks
        ticks += 1

        if ticks == 3:
            stop.set()

        return 1 // 0

    monkeypatch.setattr(Enqueuer, "tick", failing)
    monkeypatch.setattr(metrics.LAST_ENQUEUE_TIMESTAMP, "_last", 0.0)

    async with asyncio.timeout(30):
        await worker.work(world.context(), stop)

    assert metrics.LAST_ENQUEUE_TIMESTAMP.last_set == 0


async def test_a_worker_that_stops_gives_back_what_it_did_not_send(
    world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.add_user("ann")
    await world.add_edition()
    await world.enqueue()
    stop = asyncio.Event()
    loop = DigestLoop(world.context(), stop)
    real = DigestLoop._store_builds

    async def stopped(self: DigestLoop, *args: object) -> object:
        stop.set()

        return await real(self, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(DigestLoop, "_store_builds", stopped)
    await loop.run()

    ann = await world.delivery("ann")
    assert (ann["state"], ann["claimed_by"], ann["attempts"]) == ("built", None, 0)
    assert world.email.batches.attempts == []
