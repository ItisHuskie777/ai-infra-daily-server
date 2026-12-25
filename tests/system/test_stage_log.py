"""Instrumentation for QA1: the run must say how long each stage took.

The `runs` table keeps only the last stage a run reached, so the time of a run cannot
be broken down from it. These tests ask for one log record per finished stage."""

import pytest

from app.models import RunStatus
from tests.fakes.database import InjectedFault
from tests.fakes.world import World
from tests.instrumentation import logs
from tests.models import run_record

pytestmark = pytest.mark.requirement("QA1")

_MESSAGE = "Stage finished."


def _stages(caplog: pytest.LogCaptureFixture) -> list[object]:
    return [logs.field(record, "stage") for record in logs.records(caplog, _MESSAGE)]


async def test_a_sent_run_logs_each_of_its_thirteen_stages_once(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="app.pipeline.run")
    world.new_items("alpha", 2)

    outcome = await world.run()

    assert outcome.status is RunStatus.SENT
    assert _stages(caplog) == list(run_record.STAGES)


async def test_every_stage_record_carries_a_duration_in_seconds(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="app.pipeline.run")
    world.new_items("alpha", 2)

    await world.run()

    seconds = [
        logs.field(record, "seconds") for record in logs.records(caplog, _MESSAGE)
    ]

    assert len(seconds) == len(run_record.STAGES)
    assert all(isinstance(value, float) and value >= 0.0 for value in seconds)


async def test_a_dry_run_logs_the_stages_up_to_compose(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="app.pipeline.run")
    world.new_items("alpha", 2)

    await world.run(dry_run=True)

    assert _stages(caplog) == list(run_record.STAGES[:11])


async def test_a_run_with_nothing_new_logs_the_stages_it_went_through(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="app.pipeline.run")

    await world.run()

    assert _stages(caplog) == list(run_record.STAGES[:9])


async def test_a_stage_that_crashed_is_not_logged_as_finished(
    world: World, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level("INFO", logger="app.pipeline.run")
    world.new_items("alpha", 2)

    async def failing() -> int:
        raise InjectedFault("embedding failed")

    monkeypatch.setattr(
        "app.pipeline.embed.embed_pending_items", lambda _ctx: failing()
    )

    with pytest.raises(InjectedFault):
        await world.run()

    assert _stages(caplog) == ["seed", "fetch"]


async def test_a_run_skipped_by_the_schedule_logs_no_stage(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="app.pipeline.run")
    world.new_items("alpha", 2)
    await world.run()
    caplog.clear()

    await world.run()

    assert _stages(caplog) == []
