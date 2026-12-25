"""Every sequence of up to five lease operations by two runs (S1).

Two connections to one database file stand for two processes. All 3,905 sequences of
at most five operations out of {A acquires, B acquires, A releases, B releases, the
lease time passes} are executed, each holder through its own connection. Random
testing samples this space; here it is complete up to the bound, so a sequence of five
steps that lets both runs hold the lease cannot be missed.

Each operation runs to its end before the next starts. Nothing is interleaved inside
an operation, so the test shows that no order of whole operations breaks the lease,
and it takes for granted that one operation is atomic. Each is a single SQL statement,
which SQLite runs atomically; two real processes would test that assumption and are
not tested here.

Model M1 predicts every answer and every state, and the state is read back through the
connection that did not make the last call."""

import itertools
from datetime import timedelta
from pathlib import Path

import pytest

from app import settings
from app.adapters.database import SqliteDatabase
from app.repositories import RunRepository
from app.repositories._common import to_iso
from app.result import is_error
from tests.fakes.clock import SteppingClock
from tests.fakes.world import START
from tests.instrumentation.recorder import RECORDER
from tests.models import lease

pytestmark = [pytest.mark.requirement("S1"), pytest.mark.model("lease")]

_DURATION = timedelta(minutes=settings.RUN_LEASE_MINUTES)
_MAX_LENGTH = 5
_HOLDER = {"a": "run-a", "b": "run-b"}


class TwoProcesses:
    def __init__(self, path: Path) -> None:
        self.clock = SteppingClock(START)

        self._databases = {
            "a": SqliteDatabase(str(path)),
            "b": SqliteDatabase(str(path)),
        }

        self._runs = {
            name: RunRepository(database) for name, database in self._databases.items()
        }

    async def open(self) -> None:
        migrated = await self._databases["a"].migrate(settings.MIGRATIONS_DIRECTORY)
        assert not is_error(migrated)

        for database in self._databases.values():
            await database.connect()
            # NOTE: The file is thrown away after the test, so it need not survive a
            # power cut; without this each of 20,000 commits waits for the disk.
            await database.execute("PRAGMA synchronous = OFF")

    async def close(self) -> None:
        for database in self._databases.values():
            await database.close()

    async def reset(self) -> None:
        self.clock.set(START)
        await self._databases["a"].execute("DELETE FROM run_lease")

    async def apply(self, event: str) -> str | None:
        if event == lease.EXPIRE:
            self.clock.advance(_DURATION + timedelta(minutes=1))

            return None

        action, _, name = event.partition("_")

        if action == "release":
            await self._runs[name].release_lease(_HOLDER[name])

            return None

        granted = await self._runs[name].acquire_lease(
            _HOLDER[name], now=self.clock.now(), duration=_DURATION
        )

        return lease.GRANTED if granted else lease.REFUSED

    async def state_seen_by(self, name: str) -> str:
        row = await self._databases[name].fetch_one(
            "SELECT holder, expires_at FROM run_lease"
        )

        if row is None:
            return lease.FREE

        expired = str(row["expires_at"]) < to_iso(self.clock.now())
        letter = "a" if row["holder"] == _HOLDER["a"] else "b"

        return f"expired_{letter}" if expired else f"live_{letter}"


def _other(event: str) -> str:
    return "a" if event.endswith("_b") else "b"


async def test_every_sequence_of_at_most_five_operations_follows_the_model(
    tmp_path: Path,
) -> None:
    processes = TwoProcesses(tmp_path / "lease.db")
    await processes.open()

    # NOTE: An open connection keeps a thread alive, and a failed assertion would
    # then leave pytest waiting for it after the report.
    try:
        sequences = await _run_every_sequence(processes)
    finally:
        await processes.close()

    assert sequences == 3905


async def _run_every_sequence(processes: TwoProcesses) -> int:
    sequences = 0

    for length in range(1, _MAX_LENGTH + 1):
        for sequence in itertools.product(lease.MODEL.events, repeat=length):
            await processes.reset()
            RECORDER.start(lease.MODEL.name, "interleavings")
            state = lease.MODEL.initial
            believes_it_holds = {"a": False, "b": False}

            for event in sequence:
                step = lease.MODEL.step(state, event)
                answer = await processes.apply(event)
                state = await processes.state_seen_by(_other(event))

                assert state == step.target, f"{sequence}: {step.label}"
                assert answer == step.output, f"{sequence}: {step.label}"

                if event == lease.EXPIRE:
                    believes_it_holds = {"a": False, "b": False}
                elif answer is not None:
                    believes_it_holds[event[-1]] = answer == lease.GRANTED
                else:
                    believes_it_holds[event[-1]] = False

                assert not all(believes_it_holds.values()), (
                    f"{sequence}: both runs were told they hold the lease"
                )

                RECORDER.record(lease.MODEL.name, step, "interleavings")

            sequences += 1

    return sequences
