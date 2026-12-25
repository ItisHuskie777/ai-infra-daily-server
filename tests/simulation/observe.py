"""Reads which transitions of models M1 and M2 a simulated week executes.

The walks in `tests/model` call the repository themselves and report each step. In a
simulated week the pipeline makes the calls, so they are observed where they reach the
database: a layer between the context and the database recognises the six statements
that move the lease or a run record, reads the model state before and after each, and
reports the step when the model has it. A step the model does not have is kept as a
disagreement; none is expected.

This is a measure of what the week exercised. The oracle of the simulation is the
invariants, checked in `week.py`."""

import asyncio
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from pathlib import Path
from typing import override

from app.adapters.clock import ImplementsClock
from app.adapters.database import Dialect
from app.adapters.database import ImplementsDatabase
from app.adapters.database import Params
from app.adapters.database import Row
from app.repositories._common import to_iso
from app.result import OnSuccess
from tests.instrumentation.recorder import TransitionRecorder
from tests.models import lease
from tests.models import run_record
from tests.models.base import Model

ACQUIRE = "INSERT INTO run_lease"
RELEASE = "DELETE FROM run_lease"
START = "INSERT INTO runs "
ADVANCE = "UPDATE runs SET stage"
FINISH = "UPDATE runs SET finished_at = ?, outcome = ?, detail"
ABANDON = "UPDATE runs SET finished_at = ?, outcome = ? WHERE finished_at IS NULL"
_FINISH_EVENTS = {outcome: event for event, outcome in run_record.FINISH_EVENTS.items()}
_OTHER = {"a": "b", "b": "a"}


class ObservingDatabase(ImplementsDatabase):
    """Passes everything through. Reads made here to learn a model state go to the
    inner database directly and are not counted as writes."""

    __slots__ = (
        "_clock",
        "_inner",
        "_last_label",
        "_last_lease",
        "_last_started",
        "_lease_labels",
        "_one_at_a_time",
        "_recorder",
        "disagreements",
        "interrupted",
    )

    def __init__(
        self,
        inner: ImplementsDatabase,
        clock: ImplementsClock,
        recorder: TransitionRecorder,
    ) -> None:
        self._inner = inner
        self._clock = clock
        self._recorder = recorder
        self.disagreements: list[str] = []
        # Every `execute` that did not finish, with its parameters: the simulation
        # reads from it which run could not free its lease or close its record.
        self.interrupted: list[tuple[str, tuple[object, ...]]] = []
        # Model M1 has two holders. Every run has an id of its own, so ids are given
        # the letters in turn, and an id that meets another one's lease gets the
        # other letter.
        self._lease_labels: dict[str, str] = {}
        self._last_label = "b"
        self._last_lease = lease.FREE
        self._last_started: str | None = None
        self._one_at_a_time = asyncio.Lock()

    async def _lease_state(self) -> str:
        row = await self._inner.fetch_one("SELECT holder, expires_at FROM run_lease")

        if row is None:
            return lease.FREE

        letter = self._lease_labels.get(str(row["holder"]), "a")
        expired = str(row["expires_at"]) < to_iso(self._clock.now())

        return f"expired_{letter}" if expired else f"live_{letter}"

    async def _label(self, holder: str) -> str:
        if holder not in self._lease_labels:
            row = await self._inner.fetch_one("SELECT holder FROM run_lease")

            taken = (
                self._last_label
                if row is None
                else self._lease_labels.get(str(row["holder"]), "a")
            )

            self._lease_labels[holder] = _OTHER[taken]
            self._last_label = _OTHER[taken]

        return self._lease_labels[holder]

    async def _run_state(self, run_id: str) -> str:
        row = await self._inner.fetch_one(
            "SELECT finished_at, outcome FROM runs WHERE id = ?", (run_id,)
        )

        if row is None:
            return run_record.ABSENT

        if row["finished_at"] is None:
            return run_record.RUNNING

        return str(row["outcome"])

    def _report(
        self, model: Model, before: str, event: str, after: str, subject: object
    ) -> None:
        if not model.has(before, event) or model.step(before, event).target != after:
            self.disagreements.append(
                f"{model.name}: {before} --{event}--> {after} is not in the model"
            )

            self._recorder.start(model.name, subject)

            return

        self._recorder.record(model.name, model.step(before, event), subject)

    def _subjects(self, sql: str, params: Sequence[object]) -> tuple[str, list[str]]:
        """The model event a statement is, and the run ids it is an event for."""

        if sql.startswith(START):
            self._last_started = str(params[0])

            return (run_record.START, [str(params[0])])

        if sql.startswith(ADVANCE):
            return (run_record.ADVANCE, [str(params[1])])

        if sql.startswith(FINISH):
            return (_FINISH_EVENTS[str(params[1])], [str(params[-1])])

        if sql.startswith(ABANDON):
            # Every row is offered the event. Two are followed: the run that asks,
            # which has no row yet, and the last run that started one.
            earlier = [] if self._last_started is None else [self._last_started]

            return (run_record.ABANDON, [str(params[-1]), *earlier])

        return ("", [])

    async def _observed_lease_write(self, sql: str, params: Sequence[object]) -> int:
        holder = str(params[1])
        letter = await self._label(holder)
        before = await self._lease_state()
        expired = before.replace("expired", "live") == self._last_lease

        if before.startswith("expired") and expired:
            self._report(lease.MODEL, self._last_lease, lease.EXPIRE, before, None)

        changed = await self._inner.execute(sql, tuple(params))
        after = await self._lease_state()
        action = "acquire" if sql.startswith(ACQUIRE) else "release"
        self._report(lease.MODEL, before, f"{action}_{letter}", after, None)
        self._last_lease = after

        return changed

    async def _observed_run_write(self, sql: str, params: Sequence[object]) -> int:
        event, run_ids = self._subjects(sql, params)
        before = [await self._run_state(run_id) for run_id in run_ids]
        changed = await self._inner.execute(sql, tuple(params))

        for run_id, state in zip(run_ids, before, strict=True):
            self._report(
                run_record.MODEL, state, event, await self._run_state(run_id), run_id
            )

        return changed

    @property
    @override
    def dialect(self) -> Dialect:
        return self._inner.dialect

    @override
    async def connect(self) -> None:
        await self._inner.connect()

    @override
    async def close(self) -> None:
        await self._inner.close()

    async def _execute(self, sql: str, params: Params) -> int:
        if not sql.startswith((ACQUIRE, RELEASE, START, ADVANCE, FINISH, ABANDON)):
            return await self._inner.execute(sql, params)

        # Two runs may be under way at once. The state is read, the statement made
        # and the state read again as one step, as the statement itself is.
        async with self._one_at_a_time:
            if sql.startswith((ACQUIRE, RELEASE)):
                return await self._observed_lease_write(sql, tuple(params))

            return await self._observed_run_write(sql, tuple(params))

    @override
    async def execute(self, sql: str, params: Params = ()) -> int:
        finished = False

        try:
            changed = await self._execute(sql, params)
            finished = True
        finally:
            # Whatever stopped the write, a fault of the fake or the death of the
            # process, passes through; only the statement is noted.
            if not finished:
                self.interrupted.append((sql, tuple(params)))

        return changed

    @override
    async def execute_many(self, sql: str, rows: Iterable[Params]) -> None:
        finished = False

        try:
            await self._inner.execute_many(sql, rows)
            finished = True
        finally:
            if not finished:
                self.interrupted.append((sql, ()))

    @override
    async def execute_returning(self, sql: str, params: Params = ()) -> list[Row]:
        finished = False

        try:
            rows = await self._inner.execute_returning(sql, params)
            finished = True
        finally:
            if not finished:
                self.interrupted.append((sql, tuple(params)))

        return rows

    @override
    async def fetch_one(self, sql: str, params: Params = ()) -> Row | None:
        return await self._inner.fetch_one(sql, params)

    @override
    async def fetch_all(self, sql: str, params: Params = ()) -> list[Row]:
        return await self._inner.fetch_all(sql, params)

    @override
    async def now(self) -> datetime:
        return await self._inner.now()

    @override
    async def transaction(self, statements: Sequence[tuple[str, Params]]) -> None:
        finished = False

        try:
            await self._inner.transaction(statements)
            finished = True
        finally:
            if not finished:
                self.interrupted.append((statements[0][0] if statements else "", ()))

    @override
    def atomic(self) -> AbstractAsyncContextManager[None]:
        """Passed through. Only the application of a link uses it, and a link writes
        neither the lease nor a run record."""

        return self._inner.atomic()

    @override
    async def attempt[T](self, work: Callable[[], Awaitable[T]]) -> OnSuccess[T]:
        return await self._inner.attempt(work)

    @override
    async def migrate(self, directory: Path) -> OnSuccess[list[str]]:
        return await self._inner.migrate(directory)

    @override
    async def backup(self, path: Path) -> OnSuccess[None]:
        return await self._inner.backup(path)
