"""Tests of the gate and its driver (`tests/fakes/gate.py`).

Every test of an order of concurrent work stands on these two claims: the driver lets
a call answer only when nothing else can move, and `explore` visits every schedule
exactly once. A driver that released too early would offer fewer calls than really
wait, and the exploration would be complete over a smaller space than it reports. The
toy scenarios below have a number of orders that can be counted by hand."""

import asyncio
import itertools
import math
import time

import pytest

from app.adapters.database import SqliteDatabase
from tests.fakes.gate import Explicit
from tests.fakes.gate import Gate
from tests.fakes.gate import GatedDatabase
from tests.fakes.gate import Seeded
from tests.fakes.gate import explore
from tests.fakes.gate import run_schedule
from tests.fakes.gate import sample

_NAMES = "abcdefg"


def _together(count: int, *, limit: int | None = None, calls_each: int = 1):  # noqa: ANN202
    """A scenario of `count` tasks awaited together. Each makes `calls_each` gated
    calls one after the other, under a semaphore when `limit` is given, and the
    scenario returns the names of the calls in the order they answered."""

    async def scenario(gate: Gate) -> tuple[str, ...]:
        answered: list[str] = []
        semaphore = asyncio.Semaphore(limit or count)

        async def task(name: str) -> None:
            async with semaphore:
                for call in range(calls_each):
                    await gate.passage(f"{name}{call}")
                    answered.append(f"{name}{call}")

        with gate.holding():
            await asyncio.gather(*(task(name) for name in _NAMES[:count]))

        return tuple(answered)

    return scenario


class TestEveryOrder:
    def test_three_calls_answer_in_exactly_six_orders(self) -> None:
        orders = [run.result for run in explore(_together(3))]

        assert len(orders) == 6
        assert set(orders) == set(itertools.permutations(("a0", "b0", "c0")))

    @pytest.mark.parametrize("count", [1, 2, 4, 5])
    def test_n_calls_answer_in_n_factorial_orders_each_visited_once(
        self, count: int
    ) -> None:
        orders = [run.result for run in explore(_together(count))]

        assert len(orders) == math.factorial(count)
        assert len(set(orders)) == len(orders)

    def test_a_semaphore_of_two_lets_the_third_call_wait_for_a_free_place(self) -> None:
        """Two calls wait, then two again once one has answered and the third task is
        let in, then two, then one: 2 * 2 * 2 * 1 schedules, and in none of them does
        a call answer before two of the earlier tasks have."""

        runs = list(explore(_together(4, limit=2)))

        assert len(runs) == 8
        assert {run.widths for run in runs} == {(2, 2, 2, 1)}
        assert len({run.result for run in runs}) == 8

        for run in runs:
            assert run.result.index("c0") >= 1
            assert run.result.index("d0") >= 2

    def test_two_tasks_of_two_calls_each_interleave_in_six_ways(self) -> None:
        """The tree is not a permutation tree here: after the last call of one task
        only the other task is left. The orders are the 4! / (2! * 2!) ways to merge
        two sequences."""

        orders = [run.result for run in explore(_together(2, calls_each=2))]

        assert len(orders) == 6
        assert len(set(orders)) == 6

        for order in orders:
            assert order.index("a0") < order.index("a1")
            assert order.index("b0") < order.index("b1")

    def test_a_scenario_without_gated_calls_has_one_schedule(self) -> None:
        async def scenario(_gate: Gate) -> int:
            await asyncio.sleep(0)

            return 7

        runs = list(explore(scenario))

        assert [run.result for run in runs] == [7]
        assert runs[0].choices == ()

    def test_a_scenario_that_changes_between_runs_is_reported(self) -> None:
        """The walk finds the next schedule from the widths of the last run, so it is
        only complete for a scenario that repeats itself."""

        visits = itertools.count()

        async def scenario(gate: Gate) -> None:
            await _together(2 if next(visits) == 0 else 3)(gate)

        with pytest.raises(AssertionError, match="not deterministic"):
            list(explore(scenario))


class TestSchedules:
    def test_the_same_seed_gives_the_same_order(self) -> None:
        first = run_schedule(_together(5), Seeded(11))
        second = run_schedule(_together(5), Seeded(11))

        assert first.result == second.result
        assert first.choices == second.choices

    def test_twenty_seeds_give_more_than_one_order(self) -> None:
        orders = {run.result for run in sample(_together(5), range(20))}

        assert len(orders) > 1

    def test_a_recorded_schedule_runs_the_same_order_again(self) -> None:
        """This is how a failing order becomes a regression test: the choices of the
        failing run are written into the test as `Explicit([...])`."""

        for recorded in sample(_together(4, limit=2, calls_each=2), range(10)):
            replayed = run_schedule(
                _together(4, limit=2, calls_each=2), Explicit(recorded.choices)
            )

            assert replayed.result == recorded.result
            assert replayed.released == recorded.released

    def test_an_empty_schedule_is_the_order_of_creation(self) -> None:
        run = run_schedule(_together(4), Explicit())

        assert run.result == ("a0", "b0", "c0", "d0")

    def test_the_released_calls_are_named_in_order(self) -> None:
        run = run_schedule(_together(3), Explicit([2, 0, 0]))

        assert run.released == ("c0", "a0", "b0")
        assert run.widths == (3, 2, 1)

    def test_a_choice_that_names_no_waiting_call_is_an_error(self) -> None:
        with pytest.raises(AssertionError, match="2 calls are waiting"):
            run_schedule(_together(2), Explicit([2]))

    def test_a_failing_scenario_reports_its_schedule(self) -> None:
        async def scenario(gate: Gate) -> None:
            order = await _together(3)(gate)

            if order[0] == "c0":
                raise ValueError("c answered first")

        with pytest.raises(ValueError, match="c answered first") as caught:
            list(explore(scenario))

        assert "schedule: Explicit([2, 0, 0])" in caught.value.__notes__


class TestRest:
    """The driver releases a call only when no task can move without it."""

    def test_a_task_that_reaches_the_gate_late_is_waited_for(self) -> None:
        """The slow task gives the loop back fifty times before its call. A driver
        that released as soon as one call waits would offer one call, not two."""

        async def scenario(gate: Gate) -> None:
            async def slow() -> None:
                for _ in range(50):
                    await asyncio.sleep(0)

                await gate.passage("slow")

            with gate.holding():
                await asyncio.gather(slow(), gate.passage("quick"))

        runs = list(explore(scenario))

        assert [run.widths for run in runs] == [(2, 1), (2, 1)]
        assert runs[0].released == ("quick", "slow")
        assert runs[1].released == ("slow", "quick")

    def test_a_task_behind_a_chain_of_other_tasks_is_waited_for(self) -> None:
        """Each link is a task that awaits the next, so the last one starts only
        after as many turns of the loop as the chain is long."""

        async def scenario(gate: Gate) -> None:
            async def link(depth: int) -> None:
                if depth == 0:
                    await gate.passage("deep")
                else:
                    await asyncio.create_task(link(depth - 1))

            with gate.holding():
                await asyncio.gather(link(30), gate.passage("quick"))

        assert {run.widths for run in explore(scenario)} == {(2, 1)}

    def test_work_in_the_executor_is_waited_for(self) -> None:
        async def scenario(gate: Gate) -> None:
            async def through_a_thread() -> None:
                await asyncio.to_thread(sum, range(200_000))
                await gate.passage("after the thread")

            with gate.holding():
                await asyncio.gather(through_a_thread(), gate.passage("quick"))

        assert {run.widths for run in explore(scenario)} == {(2, 1)}

    def test_a_database_call_in_flight_is_waited_for(self) -> None:
        """The connection has a thread of its own; while it works the loop is idle
        and a call is waiting, which is not rest."""

        async def scenario(gate: Gate) -> None:
            database = GatedDatabase(SqliteDatabase(":memory:"), gate)

            async def through_the_database() -> None:
                for _ in range(20):
                    await database.fetch_one("SELECT 1")

                await gate.passage("after the database")

            with gate.holding():
                await asyncio.gather(through_the_database(), gate.passage("quick"))

            await database.close()

        assert {run.widths for run in explore(scenario)} == {(2, 1)}

    def test_no_deadline_passes_while_a_call_waits(self) -> None:
        """The time of the loop stands still while a call is at the gate, so a
        deadline of a millionth of a second is still met after three calls."""

        async def scenario(gate: Gate) -> str:
            with gate.holding():
                async with asyncio.timeout(1e-6):
                    await asyncio.gather(*(gate.passage(name) for name in "abc"))

            return "in time"

        assert [run.result for run in explore(scenario)] == ["in time"] * 6

    def test_a_timer_fires_once_no_call_waits_and_no_real_time_is_spent(self) -> None:
        """A task that sleeps for an hour under a deadline of two minutes, beside two
        gated calls: both calls answer first in either order, then the driver moves
        the time of the loop to the deadline."""

        async def scenario(gate: Gate) -> tuple[str, float]:
            loop = asyncio.get_running_loop()
            outcome = "slept"

            async def hang() -> None:
                nonlocal outcome

                try:
                    async with asyncio.timeout(120):
                        # smell: the gate's clock stands still; nothing waits an hour
                        await asyncio.sleep(3600)
                except TimeoutError:
                    outcome = "deadline"

            with gate.holding():
                await asyncio.gather(hang(), gate.passage("a"), gate.passage("b"))

            return outcome, loop.time()

        started = time.monotonic()
        runs = list(explore(scenario))

        assert [run.result for run in runs] == [("deadline", 120.0)] * 2
        assert time.monotonic() - started < 60

    def test_a_cancelled_call_is_not_offered_again(self) -> None:
        async def scenario(gate: Gate) -> list[str]:
            with gate.holding():
                doomed = asyncio.create_task(gate.passage("doomed"))
                kept = asyncio.create_task(gate.passage("kept"))
                await asyncio.sleep(0)
                doomed.cancel()
                await kept

            return gate.waiting()

        runs = list(explore(scenario))

        assert [run.released for run in runs] == [("kept",)]
        assert runs[0].result == []

    def test_calls_outside_the_block_pass_without_a_schedule(self) -> None:
        async def scenario(gate: Gate) -> None:
            await gate.passage("before")

            with gate.holding():
                await gate.passage("inside")

            await gate.passage("after")

        assert [run.released for run in explore(scenario)] == [("inside",)]


class TestDatabaseLane:
    def test_database_calls_pass_unless_the_gate_holds_them(self) -> None:
        async def scenario(gate: Gate) -> None:
            database = GatedDatabase(SqliteDatabase(":memory:"), gate)

            with gate.holding():
                await asyncio.gather(
                    database.fetch_one("SELECT 1"), gate.passage("call")
                )

            await database.close()

        assert [run.released for run in explore(scenario)] == [("call",)]

    def test_held_database_calls_answer_in_the_order_they_were_made(self) -> None:
        """Two reads and one other call wait. The connection serves the reads in
        order, so the schedule chooses between the older read and the other call:
        three orders, not six."""

        async def scenario(gate: Gate) -> None:
            database = GatedDatabase(SqliteDatabase(":memory:"), gate)
            await database.connect()

            with gate.holding(database=True):
                await asyncio.gather(
                    database.fetch_one("SELECT 1 AS first"),
                    database.fetch_one("SELECT 2 AS second"),
                    gate.passage("call"),
                )

            await database.close()

        orders = [run.released for run in explore(scenario)]
        first, second = "database:SELECT 1 AS", "database:SELECT 2 AS"

        assert sorted(orders) == [
            ("call", first, second),
            (first, "call", second),
            (first, second, "call"),
        ]
