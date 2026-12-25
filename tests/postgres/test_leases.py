"""The lease when several processes want it. SQLite has one writer, so only these tests
say anything about a race."""

import asyncio
from datetime import timedelta

import pytest

from app.adapters.postgres import PostgresDatabase
from app.repositories import FencedLease
from app.repositories import LeaseError
from app.repositories import LeaseRepository
from app.result import is_error
from app.result import is_success

pytestmark = pytest.mark.postgres

_MINUTE = timedelta(minutes=1)


async def _race(rivals: list[PostgresDatabase], round_: int) -> list[FencedLease]:
    outcomes = await asyncio.gather(
        *(
            LeaseRepository(rival).acquire(
                "content", holder=f"{round_}-{number}", duration=_MINUTE
            )
            for number, rival in enumerate(rivals)
        )
    )

    winners = [outcome for outcome in outcomes if is_success(outcome)]
    assert outcomes.count(LeaseError.HELD) == len(rivals) - len(winners)

    return winners


async def _publish(database: PostgresDatabase, lease: FencedLease, run: str) -> bool:
    """A fenced write as the content run makes it."""

    async with database.atomic():
        if is_error(await LeaseRepository(database).fence(lease)):
            return False

        await database.execute(
            "INSERT INTO editions (id, run_id, state, created_at) "
            "VALUES (?, ?, 'published', app_now())",
            (run, run),
        )

    return True


async def _editions(database: PostgresDatabase) -> list[object]:
    rows = await database.fetch_all("SELECT id FROM editions ORDER BY id")

    return [row["id"] for row in rows]


class TestRace:
    async def test_one_rival_wins_a_new_a_released_and_an_expired_lease(
        self, database: PostgresDatabase, rivals: list[PostgresDatabase]
    ) -> None:
        epochs: list[int] = []

        for round_ in range(20):
            winners = await _race(rivals, round_)
            assert len(winners) == 1
            epochs.append(winners[0].epoch)

            if round_ % 2 == 0:
                await LeaseRepository(database).release(winners[0])
            else:
                await database.execute(
                    "UPDATE leases SET expires_at = app_now_plus(-1)"
                )

        assert epochs == list(range(1, 21))


class TestFence:
    async def test_a_holder_that_wakes_after_a_takeover_publishes_nothing(
        self, database: PostgresDatabase, rivals: list[PostgresDatabase]
    ) -> None:
        stale = (await _race(rivals, 0))[0]
        await database.execute("UPDATE leases SET expires_at = app_now_plus(-1)")
        current = (await _race(rivals, 1))[0]

        assert not await _publish(rivals[0], stale, "stale")
        assert await _publish(rivals[1], current, "current")
        assert await _editions(database) == ["current"]

    async def test_a_takeover_waits_for_a_fenced_block_that_has_begun(
        self, database: PostgresDatabase, rivals: list[PostgresDatabase]
    ) -> None:
        """Without the lock, a takeover between the check and the write would let the
        old holder publish after the new one began."""

        lease = (await _race(rivals, 0))[0]
        await database.execute("UPDATE leases SET expires_at = app_now_plus(-1)")

        async with rivals[0].atomic():
            fenced = await LeaseRepository(rivals[0]).fence(lease)

            takeover = asyncio.create_task(
                LeaseRepository(rivals[1]).acquire(
                    "content", holder="next", duration=_MINUTE
                )
            )

            waited = await asyncio.wait({takeover}, timeout=0.3)

            await rivals[0].execute(
                "INSERT INTO editions (id, run_id, state, created_at) "
                "VALUES ('old', 'old', 'published', app_now())"
            )

        taken = await takeover
        assert fenced is None
        assert waited == (set(), {takeover})
        assert not is_error(taken)
        assert taken.epoch == lease.epoch + 1
        assert not await _publish(rivals[0], lease, "late")
        assert await _editions(database) == ["old"]
