"""Tests derived from model M1, the run lease.

Every transition of the model and every pair of consecutive transitions is executed
against the real `RunRepository` on SQLite, and the state read from the database is
compared with the model after each step. A property of single calls cannot show that a
lease taken over from a dead run can be released by its new holder and not by the old
one; a pair of transitions can."""

from datetime import timedelta

import pytest

from app import settings
from tests.fakes.world import World
from tests.model.drivers import LeaseDriver
from tests.model.walking import follow
from tests.models import lease
from tests.models import walks
from tests.models.walks import Walk

pytestmark = [pytest.mark.requirement("S1"), pytest.mark.model("lease")]

_DURATION = timedelta(minutes=settings.RUN_LEASE_MINUTES)


@pytest.mark.parametrize(
    "walk", walks.transition_walks(lease.MODEL), ids=lambda walk: walk.label
)
async def test_transition(world: World, walk: Walk) -> None:
    await follow(LeaseDriver(world), walk)


@pytest.mark.parametrize(
    "walk", walks.transition_pairs(lease.MODEL), ids=lambda walk: walk.label
)
async def test_transition_pair(world: World, walk: Walk) -> None:
    await follow(LeaseDriver(world), walk)


class TestExpiryBoundary:
    """The model has one `expire` event; these pin where exactly a lease stops being
    live. The takeover condition in the SQL is `expires_at < now`."""

    async def test_a_lease_is_live_one_second_before_it_expires(
        self, world: World
    ) -> None:
        runs = world.ctx.runs
        await runs.acquire_lease("run-a", now=world.clock.now(), duration=_DURATION)
        world.clock.advance(_DURATION - timedelta(seconds=1))

        taken = await runs.acquire_lease(
            "run-b", now=world.clock.now(), duration=_DURATION
        )

        assert taken is False

    async def test_a_lease_is_still_live_at_its_expiry_time(self, world: World) -> None:
        runs = world.ctx.runs
        await runs.acquire_lease("run-a", now=world.clock.now(), duration=_DURATION)
        world.clock.advance(_DURATION)

        taken = await runs.acquire_lease(
            "run-b", now=world.clock.now(), duration=_DURATION
        )

        assert taken is False

    async def test_a_lease_can_be_taken_just_after_its_expiry_time(
        self, world: World
    ) -> None:
        runs = world.ctx.runs
        await runs.acquire_lease("run-a", now=world.clock.now(), duration=_DURATION)
        world.clock.advance(_DURATION + timedelta(microseconds=1))

        taken = await runs.acquire_lease(
            "run-b", now=world.clock.now(), duration=_DURATION
        )

        assert taken is True

    async def test_a_takeover_starts_a_full_new_lease(self, world: World) -> None:
        runs = world.ctx.runs
        await runs.acquire_lease("run-a", now=world.clock.now(), duration=_DURATION)
        world.clock.advance(_DURATION + timedelta(minutes=1))
        await runs.acquire_lease("run-b", now=world.clock.now(), duration=_DURATION)
        world.clock.advance(_DURATION)

        retaken = await runs.acquire_lease(
            "run-a", now=world.clock.now(), duration=_DURATION
        )

        assert retaken is False

    async def test_asking_again_does_not_extend_a_live_lease(
        self, world: World
    ) -> None:
        runs = world.ctx.runs
        await runs.acquire_lease("run-a", now=world.clock.now(), duration=_DURATION)
        world.clock.advance(timedelta(minutes=60))
        await runs.acquire_lease("run-a", now=world.clock.now(), duration=_DURATION)
        world.clock.advance(timedelta(minutes=31))

        taken = await runs.acquire_lease(
            "run-b", now=world.clock.now(), duration=_DURATION
        )

        assert taken is True
