import asyncio
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from pathlib import Path
from typing import override

from app.adapters.database import Dialect
from app.adapters.database import ImplementsDatabase
from app.adapters.database import Login
from app.adapters.database import Params
from app.adapters.database import Row
from app.adapters.database import ServerState
from app.result import OnSuccess


class InjectedFault(Exception):  # noqa: N818  # Named for what it is in a test report.
    """A write or a read that failed because the test said so."""


class ProcessKilled(BaseException):
    """Stands for the process dying: it is not an `Exception`, so no handler in the
    service catches it, and every later write fails too until `revive`."""


class FaultyDatabase(ImplementsDatabase):
    """Passes everything to a real database and counts the writes (`execute`,
    `execute_returning`, `execute_many`, `transaction`). The test picks the n-th write
    from now and what happens there instead of the write:

    - `fail_at(n)` raises `InjectedFault`, an ordinary exception;
    - `cancel_at(n)` raises `asyncio.CancelledError`;
    - `kill_at(n)` raises `ProcessKilled` and keeps raising it for every later write,
      so cleanup code cannot run either, as after `kill -9`;
    - `kill_on(text)` does the same at the first write whose SQL starts with `text`,
      for a fault at a named point of the run whatever came before it.

    Reads (`fetch_one`, `fetch_all`) are counted apart from the writes, and a read can
    fail too, which is a locked or damaged file met while the run decides what to do:

    - `fail_read_at(n)` raises `InjectedFault` at the n-th read from now;
    - `fail_read_on(text)` raises it at the first read whose SQL starts with `text`.

    Reads are not counted in `writes`, so the positions of the write faults do not
    move. A read after a kill still passes, as it did before reads could fail: the
    tests read what the dead process left behind before they `revive` it."""

    __slots__ = (
        "_cancel_at",
        "_dead",
        "_fail_at",
        "_fail_read_at",
        "_fail_read_on",
        "_inner",
        "_kill_at",
        "_kill_on",
        "injected",
        "reads",
        "writes",
    )

    def __init__(self, inner: ImplementsDatabase) -> None:
        self._inner = inner
        self.writes = 0
        self.reads = 0
        self.injected = 0
        self._fail_at: int | None = None
        self._cancel_at: int | None = None
        self._kill_at: int | None = None
        self._kill_on: str | None = None
        self._fail_read_at: int | None = None
        self._fail_read_on: str | None = None
        self._dead = False

    def fail_at(self, nth: int) -> None:
        self._fail_at = self.writes + nth

    def cancel_at(self, nth: int) -> None:
        self._cancel_at = self.writes + nth

    def kill_at(self, nth: int) -> None:
        self._kill_at = self.writes + nth

    def kill_on(self, sql_prefix: str) -> None:
        self._kill_on = sql_prefix

    def fail_read_at(self, nth: int) -> None:
        self._fail_read_at = self.reads + nth

    def fail_read_on(self, sql_prefix: str) -> None:
        self._fail_read_on = sql_prefix

    def revive(self) -> None:
        """A new process starts: pending faults are gone and writes work again."""

        self._fail_read_at = None
        self._fail_read_on = None
        self._dead = False
        self._kill_on = None
        self._fail_at = None
        self._cancel_at = None
        self._kill_at = None

    @property
    def dead(self) -> bool:
        return self._dead

    def _before_write(self, sql: str) -> None:
        if self._dead:
            raise ProcessKilled

        self.writes += 1
        named = self._kill_on is not None and sql.startswith(self._kill_on)

        if named or self.writes == self._kill_at:
            self._dead = True
            self.injected += 1

            raise ProcessKilled

        if self.writes == self._fail_at:
            self._fail_at = None
            self.injected += 1

            raise InjectedFault(f"write {self.writes} failed")

        if self.writes == self._cancel_at:
            self._cancel_at = None
            self.injected += 1

            raise asyncio.CancelledError

    def _before_read(self, sql: str) -> None:
        self.reads += 1
        named = self._fail_read_on is not None and sql.startswith(self._fail_read_on)

        if named or self.reads == self._fail_read_at:
            self._fail_read_at = None
            self._fail_read_on = None
            self.injected += 1

            raise InjectedFault(f"read {self.reads} failed")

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

    @override
    async def execute(self, sql: str, params: Params = ()) -> int:
        self._before_write(sql)

        return await self._inner.execute(sql, params)

    @override
    async def execute_if_free(self, sql: str, params: Params = ()) -> int:
        self._before_write(sql)

        return await self._inner.execute_if_free(sql, params)

    @override
    async def execute_many(self, sql: str, rows: Iterable[Params]) -> None:
        self._before_write(sql)
        await self._inner.execute_many(sql, rows)

    @override
    async def execute_returning(self, sql: str, params: Params = ()) -> list[Row]:
        self._before_write(sql)

        return await self._inner.execute_returning(sql, params)

    @override
    async def fetch_one(self, sql: str, params: Params = ()) -> Row | None:
        self._before_read(sql)

        return await self._inner.fetch_one(sql, params)

    @override
    async def fetch_all(self, sql: str, params: Params = ()) -> list[Row]:
        self._before_read(sql)

        return await self._inner.fetch_all(sql, params)

    @override
    async def now(self) -> datetime:
        return await self._inner.now()

    @override
    async def transaction(self, statements: Sequence[tuple[str, Params]]) -> None:
        self._before_write(statements[0][0] if statements else "")
        await self._inner.transaction(statements)

    @override
    def atomic(self) -> AbstractAsyncContextManager[None]:
        """Not a write: the writes inside the block are counted one by one."""

        return self._inner.atomic()

    @override
    async def attempt[T](self, work: Callable[[], Awaitable[T]]) -> OnSuccess[T]:
        return await self._inner.attempt(work)

    @override
    async def server_state(self) -> ServerState:
        return await self._inner.server_state()

    @override
    async def login(self) -> Login:
        return await self._inner.login()

    @override
    async def confirms_commits(self) -> bool:
        return await self._inner.confirms_commits()

    @override
    async def migrate(self, directory: Path) -> OnSuccess[list[str]]:
        return await self._inner.migrate(directory)

    @override
    async def backup(self, path: Path) -> OnSuccess[None]:
        return await self._inner.backup(path)
