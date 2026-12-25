"""Tests derived from model M3, the delivery of one local day.

Each walk is a sequence of whole pipeline runs over fakes, with the email provider
working, refusing, or accepting the message just before the process dies. After every
run the state the next run will decide from is read back and compared with the model.
All 42 transitions run on every push; the 294 pairs are marked slow."""

import pytest

from tests.fakes.world import World
from tests.instrumentation import invariants
from tests.model.drivers import DeliveryDriver
from tests.model.walking import follow
from tests.models import delivery
from tests.models import walks
from tests.models.walks import Walk

pytestmark = [
    pytest.mark.requirement("FR7.1"),
    pytest.mark.requirement("FR2.2"),
    pytest.mark.model("delivery"),
]


async def _follow_and_check(world: World, walk: Walk) -> None:
    driver = DeliveryDriver(world)
    await driver.prepare()

    await follow(driver, walk)

    assert await invariants.items_sent_twice(world.ctx) == []
    assert await invariants.sent_without_email(world.database, world.email) == []
    assert await invariants.live_lease(world.ctx, world.clock.now()) == []


@pytest.mark.parametrize(
    "walk", walks.transition_walks(delivery.MODEL), ids=lambda walk: walk.label
)
async def test_transition(world: World, walk: Walk) -> None:
    await _follow_and_check(world, walk)


@pytest.mark.slow
@pytest.mark.parametrize(
    "walk", walks.transition_pairs(delivery.MODEL), ids=lambda walk: walk.label
)
async def test_transition_pair(world: World, walk: Walk) -> None:
    await _follow_and_check(world, walk)


class TestWhatAForcedRunSends:
    """The walks compare states, and `sent --force_ok--> sent` stays in its state
    whatever the forced run sent. A fault put in on purpose (a digest already recorded
    as sent is sent again) passed every test until these pinned what the model says in
    words."""

    async def test_a_forced_run_on_a_sent_day_builds_and_sends_a_second_digest(
        self, world: World
    ) -> None:
        driver = DeliveryDriver(world)
        await driver.prepare()
        await driver.apply(delivery.REACH_HOUR)
        await driver.apply(delivery.RUN_OK)
        first = world.email.delivered_keys

        output = await driver.apply(delivery.FORCE_OK)

        digests = await world.database.fetch_all(
            "SELECT id FROM digests WHERE delivery_status = 'sent' ORDER BY rowid"
        )

        assert output == delivery.OUT_SENT
        assert len(first) == 1
        assert world.email.delivered_keys == [str(row["id"]) for row in digests]
        assert len(digests) == 2
        assert await invariants.items_sent_twice(world.ctx) == []

    async def test_a_forced_run_after_a_failed_delivery_sends_the_stored_digest(
        self, world: World
    ) -> None:
        driver = DeliveryDriver(world)
        await driver.prepare()
        await driver.apply(delivery.REACH_HOUR)
        await driver.apply(delivery.RUN_EMAIL_FAILS)
        stored = await world.database.fetch_all("SELECT id FROM digests")

        output = await driver.apply(delivery.FORCE_OK)

        assert output == delivery.OUT_SENT
        assert world.email.delivered_keys == [str(row["id"]) for row in stored]
        assert len(await world.database.fetch_all("SELECT id FROM digests")) == 1
