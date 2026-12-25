"""The lease between operating-system processes (S1b).

`tests/model/test_lease_interleavings.py` runs every order of whole lease operations
through two connections of one process, one operation after the other. It takes for
granted that one operation is atomic when two processes run it at the same moment.
That is tested here: separate Python interpreters, each with its own connection
through the service's own database adapter, on one database file.

Each round all processes wait at a barrier and then ask for the lease at once. The
test, which is a further process and reads the file with the standard library alone,
checks that exactly one was granted the lease and that the stored holder is that
one. Then the refused processes release at once, which must change nothing, and then
the holder releases.

The processes also start as the service does: each applies the migrations to the
new file, all at the same moment, which `ImplementsDatabase.migrate` promises is
safe.

"At the same moment" means: after the barrier each process waits for the same tick
of the system-wide monotonic clock and then calls. Each records that clock before and
after its call, and the test counts the rounds in which the calls overlapped in time.
A database error in a process, such as `database is locked`, is reported as a result
of its own and fails the test."""

import asyncio
import itertools
import multiprocessing
import sqlite3
import time
from datetime import datetime
from datetime import timedelta
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Barrier
from pathlib import Path

import pytest

from app import settings
from app.adapters.database import SqliteDatabase
from app.repositories import RunRepository
from app.result import is_error
from tests.fakes.world import START

pytestmark = pytest.mark.requirement("S1b")

_DURATION = timedelta(minutes=settings.RUN_LEASE_MINUTES)
# Long enough for a loaded machine to start an interpreter and import the service; a
# process that died shows as a broken barrier or an empty queue, not as a hang.
_PATIENCE_SECONDS = 120
_TICK_NANOSECONDS = 2_000_000
_SPAWN = multiprocessing.get_context("spawn")

type Report = tuple[str, str, object]


def _next_tick() -> int:
    """Waits for the next but one tick of the monotonic clock, which is the same
    clock in every process, and returns its time. A barrier lets its processes go
    one after the other, some tens of microseconds apart; from here they start
    within the time it takes to read the clock."""

    tick = (time.monotonic_ns() // _TICK_NANOSECONDS + 2) * _TICK_NANOSECONDS

    while (now := time.monotonic_ns()) < tick:
        pass

    return now


async def _contend(
    path: str, name: str, rounds: int, barrier: Barrier, reports: Queue[Report]
) -> None:
    database = SqliteDatabase(path)
    runs = RunRepository(database)
    barrier.wait(_PATIENCE_SECONDS)

    try:
        migrated = await database.migrate(settings.MIGRATIONS_DIRECTORY)
        # NOTE: As in the interleaving test: the file is thrown away, and without
        # this every commit waits for the disk.
        await database.execute("PRAGMA synchronous = OFF")
        reports.put((name, "migrated", not is_error(migrated)))

        for _ in range(rounds):
            barrier.wait(_PATIENCE_SECONDS)
            began = _next_tick()
            granted = await runs.acquire_lease(name, now=START, duration=_DURATION)
            reports.put((name, "asked", (granted, began, time.monotonic_ns())))

            barrier.wait(_PATIENCE_SECONDS)

            if not granted:
                await runs.release_lease(name)

            reports.put((name, "refused released", None))
            barrier.wait(_PATIENCE_SECONDS)

            if granted:
                await runs.release_lease(name)

            reports.put((name, "holder released", None))
    except sqlite3.Error as error:
        reports.put((name, "error", repr(error)))
        barrier.abort()
    finally:
        await database.close()


def _contender(
    path: str, name: str, rounds: int, barrier: Barrier, reports: Queue[Report]
) -> None:
    asyncio.run(_contend(path, name, rounds, barrier, reports))


def _collect(reports: Queue[Report], count: int, kind: str) -> dict[str, object]:
    collected: dict[str, object] = {}

    for _ in range(count):
        name, reported, value = reports.get(timeout=_PATIENCE_SECONDS)
        assert reported == kind, f"{name} reported {reported}: {value}"
        collected[name] = value

    return collected


def _holders(path: Path) -> list[str]:
    # NOTE: Read with the standard library and a connection of its own, so the
    # oracle does not pass through the adapter under test.
    connection = sqlite3.connect(path, timeout=_PATIENCE_SECONDS)

    try:
        rows = connection.execute("SELECT holder FROM run_lease").fetchall()
    finally:
        connection.close()

    return [str(row[0]) for row in rows]


class _Tally:
    """What the rounds showed: who won how often, and in how many rounds the calls
    of at least two processes overlapped in time."""

    __slots__ = ("overlapping", "wins")

    def __init__(self, names: list[str]) -> None:
        self.wins = dict.fromkeys(names, 0)
        self.overlapping = 0


def _overlap(spans: list[tuple[int, int]]) -> bool:
    ordered = sorted(spans)

    return any(later[0] < earlier[1] for earlier, later in itertools.pairwise(ordered))


def _play(path: Path, *, processes: int, rounds: int) -> _Tally:
    names = [f"run-{number}" for number in range(processes)]
    barrier = _SPAWN.Barrier(processes + 1)
    reports: Queue[Report] = _SPAWN.Queue()

    children = [
        _SPAWN.Process(
            target=_contender, args=(str(path), name, rounds, barrier, reports)
        )
        for name in names
    ]

    tally = _Tally(names)

    for child in children:
        child.start()

    try:
        barrier.wait(_PATIENCE_SECONDS)
        migrated = _collect(reports, processes, "migrated")
        assert migrated == dict.fromkeys(names, True)

        for _ in range(rounds):
            assert _holders(path) == []
            barrier.wait(_PATIENCE_SECONDS)
            asked = _collect(reports, processes, "asked")
            granted = [name for name in names if asked[name][0]]  # type: ignore[index]

            assert len(granted) == 1, f"the lease was granted to {granted}"
            assert _holders(path) == granted
            tally.wins[granted[0]] += 1

            tally.overlapping += _overlap(
                [asked[name][1:] for name in names]  # type: ignore[index]
            )

            barrier.wait(_PATIENCE_SECONDS)
            _collect(reports, processes, "refused released")
            assert _holders(path) == granted

            barrier.wait(_PATIENCE_SECONDS)
            _collect(reports, processes, "holder released")

        assert _holders(path) == []
    finally:
        # A failed assertion leaves the children at the barrier; breaking it ends
        # them, and a child that is still alive after that is killed.
        barrier.abort()

        for child in children:
            child.join(_PATIENCE_SECONDS)

            if child.is_alive():
                child.kill()
                child.join()

    return tally


_ROUNDS = 200


@pytest.mark.parametrize("processes", [2, 4])
def test_of_processes_that_ask_at_the_same_moment_exactly_one_gets_the_lease(
    tmp_path: Path, processes: int, record_property: pytest.RecordProperty
) -> None:
    """The winners and the number of overlapping rounds go into the test report
    (`--junitxml`), since they differ from run to run."""

    tally = _play(tmp_path / "lease.db", processes=processes, rounds=_ROUNDS)

    record_property("wins", tally.wins)
    record_property("overlapping_rounds", tally.overlapping)
    assert sum(tally.wins.values()) == _ROUNDS
    # A round in which one call had ended before the next began is a test of two
    # calls in a row, which the interleaving test already is. How many rounds overlap
    # depends on the machine, so the count is reported and only its absence fails.
    assert tally.overlapping > 0


async def _hold_until_killed(path: str, reports: Queue[Report]) -> None:
    runs = RunRepository(SqliteDatabase(path))
    granted = await runs.acquire_lease("run-killed", now=START, duration=_DURATION)
    reports.put(("run-killed", "asked", granted))
    # The connection is never closed and the lease never released.
    await asyncio.Event().wait()


def _holder_that_is_killed(path: str, reports: Queue[Report]) -> None:
    asyncio.run(_hold_until_killed(path, reports))


async def _ask_at(path: str, moments: list[datetime], reports: Queue[Report]) -> None:
    database = SqliteDatabase(path)
    runs = RunRepository(database)

    try:
        for moment in moments:
            granted = await runs.acquire_lease(
                "run-next", now=moment, duration=_DURATION
            )

            reports.put(("run-next", "asked", granted))
    finally:
        await database.close()


def _next_run(path: str, moments: list[datetime], reports: Queue[Report]) -> None:
    asyncio.run(_ask_at(path, moments, reports))


async def _migrate(path: Path) -> None:
    database = SqliteDatabase(str(path))

    try:
        migrated = await database.migrate(settings.MIGRATIONS_DIRECTORY)
        assert not is_error(migrated)
    finally:
        await database.close()


def test_the_lease_of_a_killed_process_lasts_until_it_runs_out_and_no_longer(
    tmp_path: Path,
) -> None:
    """A process takes the lease and is killed with SIGKILL: no release, no closed
    connection, its write-ahead log left behind. Another process asks one minute
    later, at the instant the lease runs out and a microsecond after that. The time
    is passed in, as the service passes it, so the boundary is exact."""

    path = tmp_path / "lease.db"
    asyncio.run(_migrate(path))
    reports: Queue[Report] = _SPAWN.Queue()
    holder = _SPAWN.Process(target=_holder_that_is_killed, args=(str(path), reports))
    holder.start()

    try:
        assert reports.get(timeout=_PATIENCE_SECONDS) == ("run-killed", "asked", True)
    finally:
        holder.kill()
        holder.join()

    assert holder.exitcode == -9
    assert _holders(path) == ["run-killed"]

    runs_out = START + _DURATION

    moments = [
        START + timedelta(minutes=1),
        runs_out,
        runs_out + timedelta(microseconds=1),
    ]

    following = _SPAWN.Process(target=_next_run, args=(str(path), moments, reports))
    following.start()
    following.join(_PATIENCE_SECONDS)
    answers = [reports.get(timeout=_PATIENCE_SECONDS)[2] for _ in moments]

    assert following.exitcode == 0
    assert answers == [False, False, True]
    assert _holders(path) == ["run-next"]
