import pytest

from app.models import RunStatus
from tests.fakes.world import World


@pytest.mark.requirement("FR7.1")
async def test_a_due_run_sends_one_digest(world: World) -> None:
    world.new_items("alpha", 3)
    world.new_items("beta", 2)

    outcome = await world.run()

    assert outcome.status is RunStatus.SENT
    assert world.email.delivered_keys == [outcome.digest_id]


@pytest.mark.requirement("FR7.1")
async def test_a_second_run_on_the_same_day_sends_nothing(world: World) -> None:
    world.new_items("alpha", 3)
    await world.run()
    world.new_items("alpha", 2)

    outcome = await world.run()

    assert outcome.status is RunStatus.SKIPPED
    assert outcome.reason == "already_sent_today"
    assert len(world.email.delivered) == 1
