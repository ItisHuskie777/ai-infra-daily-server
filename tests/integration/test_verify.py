"""QA7: `aid verify` checks the invariants on the database it is pointed at.

Until now I1 to I6 were test code, so they could be asked of a database the tests
built and of no other. Each test here writes a state that breaks one invariant
straight into the tables, which no route through the service produces, and asks that
the command names that violation and nothing else. The states next to each violation
that must not be reported are tested with it: the boundary of a range, a lease that a
run in progress holds.

The command is called as `tests/unit/test_cli.py` calls the others: a parsed command
line and the context of the world.
"""

from datetime import timedelta

import pytest

from app import cli
from app.models import RunStatus
from app.repositories._common import to_iso
from tests.fakes.world import START
from tests.fakes.world import World

pytestmark = pytest.mark.requirement("QA7")

_CLEAN = ["no invariant is violated"]


async def verify(
    world: World, capsys: pytest.CaptureFixture[str], *words: str
) -> tuple[int, list[str]]:
    """The exit status and the printed lines of `aid verify`."""

    args = cli._build_parser().parse_args(["verify", *words])
    capsys.readouterr()
    code = await cli._COMMANDS[args.command](world.ctx, args)

    return code, capsys.readouterr().out.splitlines()


async def send_digest(world: World) -> str:
    world.new_items("alpha", 2)
    outcome = await world.run()
    assert outcome.status is RunStatus.SENT
    assert outcome.digest_id is not None

    return outcome.digest_id


async def copy_row(world: World, table: str, changes: dict[str, object]) -> None:
    """Stores the first row of the table again with some columns changed."""

    row = await world.database.fetch_one(f"SELECT * FROM {table} LIMIT 1")
    assert row is not None
    copied = {**row, **changes}
    marks = ",".join("?" * len(copied))

    await world.database.execute(
        f"INSERT INTO {table} ({','.join(copied)}) VALUES ({marks})",
        tuple(copied.values()),
    )


async def add_run(
    world: World, run_id: str, *, outcome: str | None, hours_ago: float = 0.0
) -> None:
    started = to_iso(world.clock.now() - timedelta(hours=hours_ago))

    await world.database.execute(
        "INSERT INTO runs (id, started_at, finished_at, stage, outcome) "
        "VALUES (?,?,?,?,?)",
        (run_id, started, None if outcome is None else started, "fetch", outcome),
    )


async def add_lease(world: World, holder: str, *, expires_in: timedelta) -> None:
    await world.database.execute(
        "INSERT INTO run_lease (name, holder, expires_at) VALUES ('pipeline',?,?)",
        (holder, to_iso(world.clock.now() + expires_in)),
    )


class TestACleanDatabase:
    async def test_a_new_database_violates_nothing(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert await verify(world, capsys) == (0, _CLEAN)

    async def test_a_week_of_runs_violates_nothing(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        for day in range(7):
            world.new_items("alpha", 2)
            world.new_items("beta", 1)

            if day == 3:
                world.email.fail_next(1)

            await world.run()
            world.clock.advance(timedelta(hours=1))
            await world.run()
            world.clock.advance(timedelta(hours=23))

        assert await verify(world, capsys) == (0, _CLEAN)

    async def test_the_command_changes_nothing(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await send_digest(world)
        writes = world.database.writes

        await verify(world, capsys)

        assert world.database.writes == writes


class TestI2:
    async def test_an_item_in_two_sent_digests_is_reported(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await send_digest(world)

        placed = await world.database.fetch_one(
            "SELECT json_extract(item_ids_json, '$[0]') AS item, "
            "json_array_length(item_ids_json) AS items FROM digest_events LIMIT 1"
        )

        assert placed is not None
        assert placed["items"] == 1
        await copy_row(world, "digests", {"id": "dig-again", "date": "2026-11-03"})
        await copy_row(world, "digest_events", {"digest_id": "dig-again"})

        code, lines = await verify(world, capsys)

        assert code == 1
        assert lines == [f"I2: item {placed['item']} is in 2 sent digests"]

    @pytest.mark.parametrize("status", ["pending", "failed"])
    async def test_a_second_digest_that_was_not_sent_is_not_a_repeat(
        self, world: World, capsys: pytest.CaptureFixture[str], status: str
    ) -> None:
        await send_digest(world)

        await copy_row(
            world,
            "digests",
            {"id": "dig-again", "date": "2026-11-03", "delivery_status": status},
        )

        await copy_row(world, "digest_events", {"digest_id": "dig-again"})

        assert await verify(world, capsys) == (0, _CLEAN)


class TestI3:
    async def test_a_lease_that_ran_out_and_was_not_released_is_reported(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await add_lease(world, "run-dead", expires_in=timedelta(seconds=-1))

        code, lines = await verify(world, capsys)

        assert code == 1
        assert lines == ["I3: the lease of run-dead ran out and was not released"]

    async def test_a_lease_whose_run_has_ended_is_reported(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await add_run(world, "run-done", outcome="sent")
        await add_lease(world, "run-done", expires_in=timedelta(minutes=60))

        code, lines = await verify(world, capsys)

        assert code == 1
        assert lines == ["I3: the lease is still held by run-done, which has ended"]

    @pytest.mark.parametrize("recorded", [True, False])
    async def test_a_run_in_progress_is_not_a_violation(
        self, world: World, capsys: pytest.CaptureFixture[str], recorded: bool
    ) -> None:
        """The command is run on a live database, where the hourly run may be at
        work: its lease is live and its record, once the schedule has let it start,
        has no end yet. Reporting that would make the command useless from a timer.
        The lease that expires this second is still live, as it is for a run."""

        if recorded:
            await add_run(world, "run-now", outcome=None)

        await add_lease(world, "run-now", expires_in=timedelta(0))

        assert await verify(world, capsys) == (0, _CLEAN)


class TestI4:
    async def test_a_run_without_an_end_that_holds_no_lease_is_reported(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await add_run(world, "run-lost", outcome=None)

        code, lines = await verify(world, capsys)

        assert code == 1
        assert lines == ["I4: run run-lost has no end"]

    async def test_only_the_holder_of_the_lease_is_taken_to_be_running(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await add_run(world, "run-lost", outcome=None, hours_ago=2)
        await add_run(world, "run-now", outcome=None)
        await add_lease(world, "run-now", expires_in=timedelta(minutes=60))

        code, lines = await verify(world, capsys)

        assert code == 1
        assert lines == ["I4: run run-lost has no end"]


class TestI5:
    @pytest.mark.parametrize(
        ("outcomes", "expected"),
        [
            (("failed", "crashed", "abandoned"), (0, _CLEAN)),
            (("failed", "failed", "failed", "sent", "skipped"), (0, _CLEAN)),
            (
                ("failed", "crashed", "abandoned", "failed"),
                (1, ["I5: 4 failed runs today"]),
            ),
        ],
    )
    async def test_more_than_three_failed_runs_in_a_day_are_reported(
        self,
        world: World,
        capsys: pytest.CaptureFixture[str],
        outcomes: tuple[str, ...],
        expected: tuple[int, list[str]],
    ) -> None:
        for index, outcome in enumerate(outcomes):
            await add_run(world, f"run-{index}", outcome=outcome)

        assert await verify(world, capsys) == expected

    async def test_the_day_is_the_local_day_of_the_owner(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """It is 09:00 in London. Four failures ten hours ago were yesterday's."""

        for index in range(4):
            await add_run(world, f"run-{index}", outcome="failed", hours_ago=10)

        assert world.clock.now() == START
        assert await verify(world, capsys) == (0, _CLEAN)

    async def test_forced_runs_are_named_by_the_operator(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A forced run is outside the limit and the run record does not say that a
        run was forced, so the one who forced it says how many there were."""

        for index in range(5):
            await add_run(world, f"run-{index}", outcome="failed")

        assert await verify(world, capsys, "--forced-runs", "2") == (0, _CLEAN)

        assert await verify(world, capsys, "--forced-runs", "1") == (
            1,
            ["I5: 5 failed runs today"],
        )


class TestI6:
    @pytest.mark.parametrize(
        ("weight", "shown"), [(0.19, "0.19"), (2.01, "2.01"), (-1.0, "-1.0")]
    )
    async def test_a_weight_outside_the_range_is_reported(
        self,
        world: World,
        capsys: pytest.CaptureFixture[str],
        weight: float,
        shown: str,
    ) -> None:
        await world.database.execute(
            "UPDATE sources SET weight = ? WHERE id = 'alpha'", (weight,)
        )

        code, lines = await verify(world, capsys)

        assert code == 1
        assert lines == [f"I6: source alpha has weight {shown}"]

    async def test_both_ends_of_the_range_are_inside_it(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await world.database.execute(
            "UPDATE sources SET weight = 0.2 WHERE id = 'alpha'"
        )

        await world.database.execute(
            "UPDATE sources SET weight = 2.0 WHERE id = 'beta'"
        )

        assert await verify(world, capsys) == (0, _CLEAN)

    async def test_a_source_that_is_switched_off_is_checked_too(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await world.add_source("delta", enabled=False)
        await world.database.execute("UPDATE sources SET weight = 9 WHERE id = 'delta'")

        code, lines = await verify(world, capsys)

        assert (code, lines) == (1, ["I6: source delta has weight 9.0"])


class TestSeveralAtOnce:
    async def test_every_violation_is_printed_in_the_order_of_the_invariants(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await world.database.execute("UPDATE sources SET weight = 3 WHERE id = 'beta'")
        await world.database.execute("UPDATE sources SET weight = 0 WHERE id = 'alpha'")
        await add_run(world, "run-lost", outcome=None)
        await add_lease(world, "run-dead", expires_in=timedelta(hours=-1))

        code, lines = await verify(world, capsys)

        assert code == 1

        assert lines == [
            "I3: the lease of run-dead ran out and was not released",
            "I4: run run-lost has no end",
            "I6: source alpha has weight 0.0",
            "I6: source beta has weight 3.0",
        ]
