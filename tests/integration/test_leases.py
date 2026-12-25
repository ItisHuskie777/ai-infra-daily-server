"""The rules of a lease, one caller at a time, on both engines. Callers that race are
in `tests/postgres/test_leases.py`."""

import asyncio
import time
from collections.abc import Awaitable
from collections.abc import Callable
from datetime import timedelta

import pytest

from app.adapters.database import ImplementsDatabase
from app.lease_heartbeat import LeaseHeartbeat
from app.repositories import FencedLease
from app.repositories import LeaseError
from app.repositories import LeaseRepository
from app.result import is_error
from tests.fakes.stores import OpenDatabase
from tests.instrumentation import logs

_MINUTE = timedelta(minutes=1)
_BEAT = timedelta(milliseconds=20)


async def _acquired(leases: LeaseRepository, holder: str) -> FencedLease:
    lease = await leases.acquire("content", holder=holder, duration=_MINUTE)
    assert not is_error(lease)

    return lease


async def _expire(store: ImplementsDatabase) -> None:
    await store.execute("UPDATE leases SET expires_at = app_now_plus(-1)")


class TestLease:
    async def test_a_live_lease_is_refused_to_everyone(
        self, store: ImplementsDatabase
    ) -> None:
        leases = LeaseRepository(store)
        lease = await _acquired(leases, "a")

        for holder in ("a", "b"):
            assert (
                await leases.acquire("content", holder=holder, duration=_MINUTE)
                is LeaseError.HELD
            )

        other = await leases.acquire("maintain", holder="b", duration=_MINUTE)
        assert not is_error(other)
        assert (lease.epoch, other.epoch) == (1, 1)
        assert lease.expires_at <= await store.now() + _MINUTE

    async def test_the_epoch_rises_at_every_acquisition(
        self, store: ImplementsDatabase
    ) -> None:
        leases = LeaseRepository(store)
        first = await _acquired(leases, "a")
        released = await leases.release(first)
        second = await _acquired(leases, "b")
        await _expire(store)
        third = await _acquired(leases, "a")

        assert released is None
        assert [lease.epoch for lease in (first, second, third)] == [1, 2, 3]

    async def test_an_expired_lease_that_nobody_took_is_renewed(
        self, store: ImplementsDatabase
    ) -> None:
        leases = LeaseRepository(store)
        lease = await _acquired(leases, "a")
        await _expire(store)

        renewed = await leases.renew(lease, duration=_MINUTE)

        assert not is_error(renewed)
        assert renewed.expires_at > await store.now()
        assert renewed.epoch == lease.epoch

        assert (
            await leases.acquire("content", holder="b", duration=_MINUTE)
            is LeaseError.HELD
        )

    @pytest.mark.parametrize("next_holder", ["b", "a"])
    async def test_a_lease_that_was_taken_over_is_lost_in_every_way(
        self, store: ImplementsDatabase, next_holder: str
    ) -> None:
        """The same name as holder does not help: the epoch is another one."""

        leases = LeaseRepository(store)
        stale = await _acquired(leases, "a")
        await _expire(store)
        current = await _acquired(leases, next_holder)

        assert await leases.renew(stale, duration=_MINUTE) is LeaseError.LOST
        assert await leases.fence(stale) is LeaseError.LOST
        assert await leases.release(stale) is LeaseError.LOST
        assert await leases.fence(current) is None
        assert LeaseError.LOST.service() == "leases"


async def _until(condition: Callable[[], Awaitable[bool]]) -> bool:
    give_up_at = time.monotonic() + 10

    while time.monotonic() < give_up_at:
        if await condition():
            return True

        await asyncio.sleep(0.01)  # smell: the thread beats in real time

    return False


class TestHeartbeat:
    async def test_the_lease_is_renewed_while_the_main_loop_is_blocked(
        self, open_store: OpenDatabase, store: ImplementsDatabase
    ) -> None:
        leases = LeaseRepository(store)
        lease = await _acquired(leases, "a")
        await _expire(store)

        async with LeaseHeartbeat(
            lease, connect=open_store, interval=_BEAT, duration=_MINUTE
        ) as heartbeat:
            time.sleep(0.6)  # noqa: ASYNC251  # smell: stands for a stage on the CPU

            taken = await leases.acquire("content", holder="b", duration=_MINUTE)

        assert taken is LeaseError.HELD
        assert not heartbeat.is_lost

    async def test_a_takeover_is_noticed_and_ends_the_beats(
        self,
        open_store: OpenDatabase,
        store: ImplementsDatabase,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        leases = LeaseRepository(store)
        stale = await _acquired(leases, "a")
        await _expire(store)
        current = await _acquired(leases, "b")

        async with LeaseHeartbeat(
            stale, connect=open_store, interval=_BEAT, duration=_MINUTE
        ) as heartbeat:

            async def noticed() -> bool:
                return heartbeat.is_lost

            assert await _until(noticed)

        assert await leases.fence(current) is None

        assert logs.interface_record(caplog, "Another holder took the lease.") == {
            "lease": "content"
        }

    async def test_a_failed_renewal_is_logged_and_tried_again(
        self,
        open_store: OpenDatabase,
        store: ImplementsDatabase,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        leases = LeaseRepository(store)
        lease = await _acquired(leases, "a")
        await store.execute("UPDATE leases SET expires_at = '2026'")
        await store.execute("ALTER TABLE leases RENAME TO hidden")

        async def failed() -> bool:
            return len(caplog.records) > 0

        async def renewed() -> bool:
            row = await store.fetch_one("SELECT expires_at FROM leases")

            return row is not None and row["expires_at"] != "2026"

        async with LeaseHeartbeat(
            lease, connect=open_store, interval=_BEAT, duration=_MINUTE
        ) as heartbeat:
            assert await _until(failed)
            await store.execute("ALTER TABLE hidden RENAME TO leases")
            assert await _until(renewed)

        assert not heartbeat.is_lost

        assert logs.interface_records(caplog, "The lease could not be renewed.")[0] == {
            "lease": "content"
        }
