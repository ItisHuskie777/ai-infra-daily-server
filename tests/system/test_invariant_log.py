"""QA7 at the end of a run: the service checks its stored state and says so.

`aid verify` is a command someone has to run. A run is the one thing that happens
every hour, so it ends with the checks that are cheap and valid at that moment, and
writes one record at error level for each violation. The record is the whole effect:
the outcome of the run, what it stored and what it sent are those of a run that
checked nothing."""

from datetime import timedelta

import pydantic
import pytest

from app.models import RunStatus
from tests.fakes.database import InjectedFault
from tests.fakes.database import ProcessKilled
from tests.fakes.world import World
from tests.instrumentation import logs
from tests.system.conftest import digests
from tests.system.conftest import lease_holders
from tests.system.conftest import runs

pytestmark = pytest.mark.requirement("QA7")

_MESSAGE = "Invariant violated."


def _violations(caplog: pytest.LogCaptureFixture) -> list[tuple[object, object]]:
    return [
        (found["invariant"], found["detail"])
        for found in logs.interface_records(caplog, _MESSAGE)
    ]


async def test_a_run_on_a_sound_database_logs_no_violation(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    world.new_items("alpha", 2)

    outcome = await world.run()

    (checked,) = logs.records(caplog, "Invariants checked.")
    assert outcome.status is RunStatus.SENT
    assert logs.field(checked, "violations") == 0
    assert logs.interface_records(caplog, _MESSAGE) == []
    assert float(str(logs.field(checked, "seconds"))) >= 0.0
    assert _violations(caplog) == []


async def test_a_run_logs_one_error_record_for_each_violation_it_finds(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """The second run of the day is skipped by the schedule, as twenty-three of the
    day's twenty-four are. If only a run that sends checked, a state broken at noon
    would be reported the next morning."""

    caplog.set_level("INFO")
    world.new_items("alpha", 2)
    await world.run()
    caplog.clear()
    await world.database.execute("UPDATE sources SET weight = 2.5 WHERE id = 'alpha'")
    await world.database.execute("UPDATE sources SET weight = 0.1 WHERE id = 'beta'")

    outcome = await world.run()

    records = logs.records(caplog, _MESSAGE)

    assert _violations(caplog) == [
        ("I6", "source alpha has weight 2.5"),
        ("I6", "source beta has weight 0.1"),
    ]

    assert {record.levelname for record in records} == {"ERROR"}
    assert {record.name for record in records} == {"app.pipeline.run"}
    assert (outcome.status, outcome.reason) == (RunStatus.SKIPPED, "already_sent_today")


async def test_a_violation_does_not_change_what_the_run_does(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Yesterday's digest is stored a second time under another day, so its items
    are in two sent digests. The check reports that. Refusing to send, repairing the
    rows or failing the run would each be a decision about the owner's digest made
    from a diagnosis."""

    world.new_items("alpha", 2)
    await world.run()
    row = await world.database.fetch_one("SELECT * FROM digests")
    placed = await world.database.fetch_all("SELECT * FROM digest_events")
    assert row is not None

    copies = [{**row, "id": "dig-again", "date": "2026-11-01"}] + [
        {**placement, "digest_id": "dig-again"} for placement in placed
    ]

    for table, copied in zip(
        ["digests", *["digest_events"] * len(placed)], copies, strict=True
    ):
        await world.database.execute(
            f"INSERT INTO {table} ({','.join(copied)}) "
            f"VALUES ({','.join('?' * len(copied))})",
            tuple(copied.values()),
        )

    world.clock.advance(timedelta(days=1))
    world.new_items("beta", 2)
    caplog.clear()

    outcome = await world.run()

    assert [invariant for invariant, _ in _violations(caplog)] == ["I2", "I2"]
    assert (outcome.status, outcome.reason) == (RunStatus.SENT, "sent")
    assert [run.outcome for run in await runs(world)] == [RunStatus.SENT] * 2
    assert [d.delivery_status for d in await digests(world)] == ["sent"] * 3
    assert len(world.email.delivered) == 2
    assert await lease_holders(world) == []


async def test_a_run_that_crashes_reports_the_state_it_crashed_on(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """A weight outside its range cannot be read into a `Source`, so every run that
    reaches the sources crashes on it. The run record says `ValidationError`; the
    violation record says which source and which weight."""

    caplog.set_level("INFO")
    world.new_items("alpha", 2)
    await world.database.execute("UPDATE sources SET weight = 2.5 WHERE id = 'gamma'")

    with pytest.raises(pydantic.ValidationError):
        await world.run()

    assert _violations(caplog) == [("I6", "source gamma has weight 2.5")]
    assert [run.outcome for run in await runs(world)] == [RunStatus.CRASHED]
    assert await lease_holders(world) == []
    assert world.email.attempts == []


async def test_a_run_that_repairs_a_state_does_not_report_it(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """A run killed an hour and a half ago left its lease and an open record. The
    next run takes the lease over and closes the record before it does anything
    else, so at its end there is nothing to report."""

    caplog.set_level("INFO")
    world.new_items("alpha", 2)
    world.database.kill_at(8)

    with pytest.raises(ProcessKilled):
        await world.run()

    world.database.revive()
    world.clock.advance(timedelta(minutes=91))
    outcome = await world.run()

    assert outcome.status is RunStatus.SENT
    assert _violations(caplog) == []


async def test_a_lease_left_by_a_run_without_a_record_is_reported_by_that_run(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """A run the schedule turns away takes the lease and writes no record. When its
    release fails the lease stays, and nothing stored says that its holder is over:
    only the run itself knows. Found by three mutants that passed no run id to the
    check and survived."""

    caplog.set_level("INFO")
    world.new_items("alpha", 2)
    await world.run()
    caplog.clear()
    # NOTE: The third write of a run that is not due is the release of its lease.
    world.database.fail_at(3)

    with pytest.raises(InjectedFault):
        await world.run()

    holders = await lease_holders(world)

    assert len(holders) == 1

    assert _violations(caplog) == [
        ("I3", f"the lease is still held by {holders[0]}, which has ended")
    ]

    assert [run.outcome for run in await runs(world)] == [RunStatus.SENT]


async def test_a_check_that_cannot_read_does_not_fail_the_run(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    world.new_items("alpha", 2)
    world.database.fail_read_on("SELECT holder, expires_at FROM run_lease")

    outcome = await world.run()

    assert outcome.status is RunStatus.SENT
    assert world.database.injected == 1
    assert [record.levelname for record in logs.records(caplog, _MESSAGE)] == []
    assert logs.interface_record(caplog, "Invariant check failed.") == {}
    assert len(world.email.delivered) == 1
