"""A gate in front of the fakes and a driver that decides which waiting call answers
next, so that a test chooses the order in which concurrent work finishes.

The fakes answer at once, so without the gate a group of tasks awaited together always
finishes in the order it was created. With the gate each call of a gated fake waits.
When nothing else in the event loop can move, the driver lets one waiting call through,
picked by a schedule: a list of choices, or a seeded generator. `explore` runs a
scenario once for every schedule there is; `run_schedule` runs it for one.

**When is the system at rest?** The driver needs to know that every task is either
finished or blocked on something only the gate can end. It does not poll for that. It
is the selector of the event loop: an `asyncio` loop asks its selector to wait (a
timeout that is not zero) only when it has no callback ready to run and no timer due.
At that moment a task can be woken by three things only.

1. A file descriptor. The loop has one, its wake-up pipe, written when another thread
   hands a result back. The threads that do so are the database connection and the
   default executor. `Gate.busy` counts every call of either from before it starts
   until its result is back in the loop, so `busy == 0` means no thread holds work.
2. A timer. The time of the loop is a number that only the driver changes, so no
   timer comes due by itself. While a call is at the gate the driver releases a call
   and leaves the time alone: no deadline passes while a call waits. When no call
   waits and a timer is all that is left, the driver moves the time to it, so a
   scripted hang still runs into its deadline, without real waiting.
3. The driver.

So "the loop wants to wait and `busy == 0`" implies that only a release can change
anything, and the release that follows is a real choice among all calls that could
answer next. The other way round, a loop that is at rest has run out of callbacks, so
it reaches the selector in its next iteration; the driver never waits too long either.

A database call can wait at the gate too (`holding(database=True)`). The service has
one connection behind one lock, which serves calls first come, first served, so only
the oldest waiting database call is offered to the schedule. That makes every `await`
of the service a point where another task's answer can arrive first, which is the
granularity the real loop has."""

import asyncio
import contextvars
import random
import selectors
from abc import ABC
from abc import abstractmethod
from collections.abc import AsyncGenerator
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Coroutine
from collections.abc import Generator
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from concurrent.futures import Executor
from contextlib import asynccontextmanager
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import override

import pydantic

from app import settings
from app.adapters.database import Dialect
from app.adapters.database import ImplementsDatabase
from app.adapters.database import Params
from app.adapters.database import Row
from app.adapters.email import BatchFailure
from app.adapters.email import EmailMessage
from app.adapters.email import SentBatch
from app.adapters.http import HttpResponse
from app.context import AbstractContext
from app.models import Source
from app.models import SourceItem
from app.result import OnSuccess
from app.vectors import Vector
from tests.fakes.adapters import ScriptedAdapter
from tests.fakes.email import RecordingEmail
from tests.fakes.embeddings import HashEmbeddings
from tests.fakes.http import TableHttp
from tests.fakes.llm import ScriptedLlm

DATABASE_LANE = "database"


class ImplementsChooser(ABC):
    @abstractmethod
    def choose(self, count: int) -> int:
        """Which of `count` waiting calls answers next, counted in order of arrival."""


class Explicit(ImplementsChooser):
    """Follows a list of choices; once the list is used up the oldest waiting call
    answers. A choice that names a call that is not there means the list was recorded
    from another scenario, and that is an error, not something to round off."""

    __slots__ = ("_choices", "_position")

    def __init__(self, choices: Sequence[int] = ()) -> None:
        self._choices = tuple(choices)
        self._position = 0

    @override
    def choose(self, count: int) -> int:
        if self._position >= len(self._choices):
            return 0

        choice = self._choices[self._position]
        self._position += 1

        assert 0 <= choice < count, (
            f"choice {self._position} of the schedule is {choice}, "
            f"and {count} calls are waiting"
        )

        return choice


class Seeded(ImplementsChooser):
    """Draws every choice from a generator with the given seed."""

    __slots__ = ("_random",)

    def __init__(self, seed: int) -> None:
        self._random = random.Random(seed)

    @override
    def choose(self, count: int) -> int:
        return self._random.randrange(count)


class _Waiting:
    __slots__ = ("answer", "label", "lane")

    def __init__(
        self, label: str, lane: str | None, answer: asyncio.Future[None]
    ) -> None:
        self.label = label
        self.lane = lane
        self.answer = answer


class Gate:
    """Holds the calls that wait and records what the schedule chose.

    `choices[i]` is the i-th choice and `widths[i]` how many calls it was made among;
    `released` names the calls in the order they answered. `busy` counts work that
    another thread is doing for the loop, and `driving` is true while the scenario
    runs: the loop that starts and ends around it is left alone."""

    __slots__ = (
        "_chooser",
        "_holding",
        "_holding_database",
        "_waiting",
        "busy",
        "choices",
        "driving",
        "released",
        "widths",
    )

    def __init__(self, chooser: ImplementsChooser) -> None:
        self._chooser = chooser
        self.driving = False
        self._holding = False
        self._holding_database = False
        self._waiting: list[_Waiting] = []
        self.busy = 0
        self.choices: list[int] = []
        self.widths: list[int] = []
        self.released: list[str] = []

    @contextmanager
    def holding(self, *, database: bool = False) -> Generator[None]:
        """Calls made inside the block wait at the gate. Outside it they pass, so a
        test can arrange its world and read the result without a schedule."""

        self._holding = True
        self._holding_database = database

        try:
            yield
        finally:
            self._holding = False
            self._holding_database = False

    async def passage(self, label: str, *, lane: str | None = None) -> None:
        """Returns when the schedule lets this call answer."""

        if not self._holding or (lane == DATABASE_LANE and not self._holding_database):
            return

        answer = asyncio.get_running_loop().create_future()
        waiting = _Waiting(label, lane, answer)
        self._waiting.append(waiting)

        try:
            await answer
        finally:
            # NOTE: A call cancelled while it waits (a deadline, a failing sibling)
            # must not be offered to the schedule afterwards.
            if waiting in self._waiting:
                self._waiting.remove(waiting)

    @contextmanager
    def working(self) -> Generator[None]:
        """Around work that a thread does for the loop."""

        self.busy += 1

        try:
            yield
        finally:
            self.busy -= 1

    def waiting(self) -> list[str]:
        """The calls the schedule can choose among now, oldest first."""

        return [waiting.label for waiting in self._choosable()]

    def release_one(self) -> bool:
        """Lets one waiting call answer; False when no call waits. Called by the loop
        when it has nothing left to run and no thread is at work."""

        choosable = self._choosable()

        if len(choosable) == 0:
            return False

        choice = self._chooser.choose(len(choosable))
        chosen = choosable[choice]
        self.choices.append(choice)
        self.widths.append(len(choosable))
        self.released.append(chosen.label)
        self._waiting.remove(chosen)
        chosen.answer.set_result(None)

        return True

    def _choosable(self) -> list[_Waiting]:
        lanes_seen: set[str] = set()
        choosable: list[_Waiting] = []

        for waiting in self._waiting:
            if waiting.lane is None:
                choosable.append(waiting)
            elif waiting.lane not in lanes_seen:
                # Only the oldest call of a lane: the lane serves in order of arrival.
                lanes_seen.add(waiting.lane)
                choosable.append(waiting)

        return choosable


class _LoopClock:
    __slots__ = ("seconds",)

    def __init__(self) -> None:
        self.seconds = 0.0


class _DrivingSelector(selectors.BaseSelector):
    """The selector of the loop, with one change: when the loop asks to wait, a call
    at the gate is released instead, and when none waits and no thread is at work the
    clock of the loop is moved to the timer it would have waited for. See the module
    text for why that moment is the right one."""

    def __init__(self, gate: Gate, clock: _LoopClock) -> None:
        self._gate = gate
        self._clock = clock
        self._inner = selectors.DefaultSelector()

    @override
    def select(
        self, timeout: float | None = None
    ) -> list[tuple[selectors.SelectorKey, int]]:
        wants_to_wait = timeout is None or timeout > 0
        at_rest = self._gate.driving and self._gate.busy == 0

        if not (wants_to_wait and at_rest):
            return self._inner.select(timeout)

        if self._gate.release_one():
            return []

        if timeout is None:
            # Nothing waits at the gate and no timer is set: what is left is work
            # the gate does not count, and the loop waits for it as it always would.
            return self._inner.select(timeout)

        self._clock.seconds += timeout

        return []

    @override
    def register(
        self, fileobj: object, events: int, data: object = None
    ) -> selectors.SelectorKey:
        return self._inner.register(fileobj, events, data)  # type: ignore[arg-type]

    @override
    def unregister(self, fileobj: object) -> selectors.SelectorKey:
        return self._inner.unregister(fileobj)  # type: ignore[arg-type]

    @override
    def modify(
        self, fileobj: object, events: int, data: object = None
    ) -> selectors.SelectorKey:
        return self._inner.modify(fileobj, events, data)  # type: ignore[arg-type]

    @override
    def close(self) -> None:
        self._inner.close()

    @override
    def get_map(self) -> Mapping[object, selectors.SelectorKey]:  # type: ignore[override]
        return self._inner.get_map()


class _DrivenLoop(asyncio.SelectorEventLoop):
    """A loop whose time stands still unless the driver moves it, and which counts
    work given to the executor as busy, as `GatedDatabase` does for the database
    thread."""

    def __init__(self, gate: Gate) -> None:
        self._clock = _LoopClock()
        super().__init__(_DrivingSelector(gate, self._clock))
        self._gate = gate

    @override
    def time(self) -> float:
        return self._clock.seconds

    @override
    def run_in_executor[T](  # type: ignore[override]
        self, executor: Executor | None, func: Callable[..., T], *args: object
    ) -> asyncio.Future[T]:
        self._gate.busy += 1
        future = super().run_in_executor(executor, func, *args)
        future.add_done_callback(self._work_done)

        return future

    def _work_done(self, _future: asyncio.Future[object]) -> None:
        self._gate.busy -= 1


class Run[T]:
    """What one schedule gave, and the schedule itself: `Explicit(choices)` runs the
    same order again."""

    __slots__ = ("choices", "released", "result", "widths")

    def __init__(self, result: T, gate: Gate) -> None:
        self.result = result
        self.choices = tuple(gate.choices)
        self.widths = tuple(gate.widths)
        self.released = tuple(gate.released)


type Scenario[T] = Callable[[Gate], Coroutine[object, object, T]]


def run_schedule[T](scenario: Scenario[T], chooser: ImplementsChooser) -> Run[T]:
    """Runs the scenario in a loop of its own under one schedule. An exception of the
    scenario is passed on with the schedule that led to it in a note."""

    gate = Gate(chooser)

    async def driven() -> T:
        gate.driving = True

        try:
            return await scenario(gate)
        finally:
            gate.driving = False

    with asyncio.Runner(loop_factory=lambda: _DrivenLoop(gate)) as runner:
        try:
            # NOTE: A context of its own, so that nothing set in one schedule is seen
            # by the next.
            result = runner.run(driven(), context=contextvars.Context())
        except Exception as error:
            error.add_note(f"schedule: Explicit({gate.choices})")
            error.add_note(f"calls in the order they answered: {gate.released}")

            raise

    return Run(result, gate)


def _schedule_after(choices: Sequence[int], widths: Sequence[int]) -> list[int] | None:
    """The next schedule in depth-first order: the last choice that has a later
    sibling moves to it and everything after it is dropped."""

    for position in reversed(range(len(choices))):
        if choices[position] + 1 < widths[position]:
            return [*choices[:position], choices[position] + 1]

    return None


def explore[T](scenario: Scenario[T]) -> Iterator[Run[T]]:
    """One run for every schedule the scenario has, each exactly once.

    The schedules form a tree: a node is a moment of rest, its children are the calls
    that wait there. The number of children changes along a path, since an answer can
    start new calls and a semaphore lets the next task in. The walk is depth-first and
    keeps no state between runs except the path: a run follows a prefix of choices and
    then takes the oldest call until the scenario ends, and the next prefix is found
    from the widths that run recorded. This needs a scenario that does the same thing
    for the same choices; a prefix whose widths differ on the second visit is reported
    as an error of the scenario."""

    prefix: list[int] | None = []
    widths_seen: tuple[int, ...] = ()

    while prefix is not None:
        run = run_schedule(scenario, Explicit(prefix))
        shared = len(prefix)

        assert run.widths[:shared] == widths_seen[:shared], (
            "the scenario is not deterministic: the same choices "
            f"{prefix[:shared]} met {widths_seen[:shared]} waiting calls "
            f"and then {run.widths[:shared]}"
        )

        widths_seen = run.widths

        yield run

        prefix = _schedule_after(run.choices, run.widths)


def sample[T](scenario: Scenario[T], seeds: Iterable[int]) -> Iterator[Run[T]]:
    """One run for each seed."""

    for seed in seeds:
        yield run_schedule(scenario, Seeded(seed))


class GatedAdapter(ScriptedAdapter):
    __slots__ = ("_gate",)

    def __init__(self, gate: Gate) -> None:
        super().__init__()
        self._gate = gate

    @override
    async def fetch(
        self, ctx: AbstractContext, source: Source
    ) -> OnSuccess[list[SourceItem]]:
        await self._gate.passage(f"fetch:{source.id}")

        return await super().fetch(ctx, source)


class GatedHttp(TableHttp):
    __slots__ = ("_gate",)

    def __init__(self, gate: Gate) -> None:
        super().__init__()
        self._gate = gate

    @override
    async def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = settings.SOURCE_FETCH_TIMEOUT_SECONDS,
    ) -> OnSuccess[HttpResponse]:
        await self._gate.passage(f"get:{url}")

        return await super().get(url, headers=headers, timeout_seconds=timeout_seconds)


class GatedLlm(ScriptedLlm):
    __slots__ = ("_gate",)

    def __init__(self, gate: Gate) -> None:
        super().__init__()
        self._gate = gate

    @override
    async def complete_json[M: pydantic.BaseModel](
        self,
        *,
        system: str,
        user: str,
        schema: type[M],
        temperature: float = 0.2,
    ) -> OnSuccess[M]:
        await self._gate.passage(f"model:{schema.__name__}")

        return await super().complete_json(
            system=system, user=user, schema=schema, temperature=temperature
        )


class GatedEmbeddings(HashEmbeddings):
    __slots__ = ("_gate",)

    def __init__(self, gate: Gate) -> None:
        super().__init__()
        self._gate = gate

    @override
    async def embed(self, texts: Sequence[str]) -> list[Vector]:
        await self._gate.passage(f"embed:{len(texts)}")

        return await super().embed(texts)


class GatedEmail(RecordingEmail):
    __slots__ = ("_gate",)

    def __init__(self, gate: Gate) -> None:
        super().__init__()
        self._gate = gate

    @override
    async def send(
        self, *, to: str, subject: str, html: str, text: str, idempotency_key: str
    ) -> OnSuccess[str]:
        await self._gate.passage(f"email:{idempotency_key}")

        return await super().send(
            to=to,
            subject=subject,
            html=html,
            text=text,
            idempotency_key=idempotency_key,
        )

    @override
    async def send_batch(
        self, messages: Sequence[EmailMessage], *, idempotency_key: str
    ) -> SentBatch | BatchFailure:
        await self._gate.passage(f"email-batch:{idempotency_key}")

        return await super().send_batch(messages, idempotency_key=idempotency_key)


def _statement(sql: str) -> str:
    return f"database:{' '.join(sql.split()[:3])}"


class GatedDatabase(ImplementsDatabase):
    """Passes everything to the database it wraps. Every call counts as busy while the
    connection thread works on it, and a read or write waits at the gate first when
    the gate holds database calls."""

    __slots__ = ("_gate", "_inner")

    def __init__(self, inner: ImplementsDatabase, gate: Gate) -> None:
        self._inner = inner
        self._gate = gate

    @property
    @override
    def dialect(self) -> Dialect:
        return self._inner.dialect

    @override
    async def connect(self) -> None:
        with self._gate.working():
            await self._inner.connect()

    @override
    async def close(self) -> None:
        with self._gate.working():
            await self._inner.close()

    @override
    async def execute(self, sql: str, params: Params = ()) -> int:
        await self._gate.passage(_statement(sql), lane=DATABASE_LANE)

        with self._gate.working():
            return await self._inner.execute(sql, params)

    @override
    async def execute_many(self, sql: str, rows: Iterable[Params]) -> None:
        await self._gate.passage(_statement(sql), lane=DATABASE_LANE)

        with self._gate.working():
            await self._inner.execute_many(sql, rows)

    @override
    async def execute_returning(self, sql: str, params: Params = ()) -> list[Row]:
        await self._gate.passage(_statement(sql), lane=DATABASE_LANE)

        with self._gate.working():
            return await self._inner.execute_returning(sql, params)

    @override
    async def fetch_one(self, sql: str, params: Params = ()) -> Row | None:
        await self._gate.passage(_statement(sql), lane=DATABASE_LANE)

        with self._gate.working():
            return await self._inner.fetch_one(sql, params)

    @override
    async def fetch_all(self, sql: str, params: Params = ()) -> list[Row]:
        await self._gate.passage(_statement(sql), lane=DATABASE_LANE)

        with self._gate.working():
            return await self._inner.fetch_all(sql, params)

    @override
    async def now(self) -> datetime:
        with self._gate.working():
            return await self._inner.now()

    @override
    async def transaction(self, statements: Sequence[tuple[str, Params]]) -> None:
        first = statements[0][0] if statements else ""
        await self._gate.passage(_statement(first), lane=DATABASE_LANE)

        with self._gate.working():
            await self._inner.transaction(statements)

    @override
    @asynccontextmanager
    async def atomic(self) -> AsyncGenerator[None]:
        """The block opens and closes on the connection thread, which counts as busy
        meanwhile. The block itself is no choice point: the calls inside it are."""

        block = self._inner.atomic()

        with self._gate.working():
            await block.__aenter__()

        try:
            yield
        except BaseException as cause:
            with self._gate.working():
                await block.__aexit__(type(cause), cause, cause.__traceback__)

            raise
        else:
            with self._gate.working():
                await block.__aexit__(None, None, None)

    @override
    async def attempt[T](self, work: Callable[[], Awaitable[T]]) -> OnSuccess[T]:
        return await self._inner.attempt(work)

    @override
    async def migrate(self, directory: Path) -> OnSuccess[list[str]]:
        with self._gate.working():
            return await self._inner.migrate(directory)

    @override
    async def backup(self, path: Path) -> OnSuccess[None]:
        with self._gate.working():
            return await self._inner.backup(path)
