import asyncio
import sqlite3
import time
from abc import ABC
from abc import abstractmethod
from collections.abc import AsyncGenerator
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import NamedTuple
from typing import override

import aiosqlite

from app import logging
from app.adapters import clock as system_clock
from app.adapters.clock import ImplementsClock
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error
from app.timestamps import to_iso

type Row = Mapping[str, object]
type Params = Sequence[object]

logger = logging.get_logger(__name__)

# How long a connection asks for the write-ahead log while another one holds the
# file, and how long it waits between two requests.
_SET_UP_PATIENCE_SECONDS = 5.0
_SET_UP_RETRY_SECONDS = 0.01


class DatabaseError(ServiceError):
    MIGRATION_FAILED = "migration_failed"
    # Whether a write of the work took effect is not known.
    FAILED = "failed"

    @override
    def service(self) -> str:
        return "database"


class ServerState(NamedTuple):
    # False on a standby, and on a server that was set to refuse writes.
    is_writable: bool
    # Whether a commit waits until a standby has it too.
    replicates_synchronously: bool


class Login(NamedTuple):
    """Who a connection is, and how much room the server has for more of them."""

    role: str
    is_superuser: bool
    # The roles whose rights it has, its own among them.
    has_rights_of: frozenset[str]
    # The roles it belongs to in any way; it may be able to take their place.
    belongs_to: frozenset[str]
    # Without those that the server keeps for its administrators.
    connections: int


@dataclass(frozen=True, slots=True)
class Given:
    """Rows of values as a table for one statement: a query and its parameters."""

    source: str
    params: Params


@dataclass(frozen=True, slots=True)
class Dialect:
    """What the engines do not share; everything else in a repository is one text."""

    # Also the folder of the engine's files under `migrations/`.
    name: str
    # Ends a SELECT that picks rows to work on; empty on SQLite, which has one writer.
    skip_locked: str
    # Ends a SELECT that locks its rows in the order it names; empty on SQLite too.
    for_update: str
    # Whether a parameter can be an array. A statement on many rows of values has then
    # one text, and one plan, for any number of them.
    has_arrays: bool

    def given(self, columns: Mapping[str, str], rows: Sequence[Params]) -> Given:
        """`columns` are names and types of PostgreSQL, written in a repository. There
        MUST be at least one row."""

        names = ", ".join(columns)

        if self.has_arrays:
            arrays = ", ".join(f"?::{kind}[]" for kind in columns.values())

            return Given(
                source=f"SELECT * FROM unnest({arrays}) AS row ({names})",  # nosec B608
                params=[
                    # What the adapter does for a single text: no NUL is let through.
                    [
                        value.replace("\x00", "") if isinstance(value, str) else value
                        for value in column
                    ]
                    for column in zip(*rows, strict=True)
                ],
            )

        first = ", ".join(f"? AS {name}" for name in columns)
        others = f" UNION ALL SELECT {', '.join('?' * len(columns))}"

        return Given(
            source=f"SELECT {first}{others * (len(rows) - 1)}",
            params=[value for row in rows for value in row],
        )

    def claim(
        self,
        *,
        table: str,
        where: str,
        order_by: str,
        assignments: str,
        returning: str,
        key: str = "id",
    ) -> str:
        """The statement by which one of several workers takes rows that no other
        worker is taking. Its parameters are those of `where`, then the limit, then
        those of `assignments`. The arguments are fragments written in a repository,
        never values. `returning` names its columns: `*` differs between engines."""

        return (
            f"WITH claimable AS MATERIALIZED (SELECT {key} AS claimable_key "  # nosec B608
            f"FROM {table} WHERE {where} ORDER BY {order_by} LIMIT ? "
            f"{self.skip_locked}) UPDATE {table} SET {assignments} FROM claimable "
            f"WHERE {table}.{key} = claimable.claimable_key RETURNING {returning}"
        )

    def change_in_order(self, *, table: str, where: str, assignments: str) -> str:
        """Changes rows in the order of their ids, and returns the ids. Two such
        statements that meet on the same rows wait for each other, while plain updates
        lock them in any order and can end in a deadlock. The parameters are those of
        `where`, then those of `assignments`."""

        return (
            "WITH chosen AS MATERIALIZED (SELECT id AS chosen_id "  # nosec B608
            f"FROM {table} WHERE {where} ORDER BY id {self.for_update}) "
            f"UPDATE {table} SET {assignments} FROM chosen "
            f"WHERE {table}.id = chosen.chosen_id RETURNING {table}.id"
        )


SQLITE = Dialect(name="sqlite", skip_locked="", for_update="", has_arrays=False)


class ImplementsDatabase(ABC):
    @property
    @abstractmethod
    def dialect(self) -> Dialect: ...

    @abstractmethod
    async def connect(self) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...

    @abstractmethod
    async def execute(self, sql: str, params: Params = ()) -> int:
        """Returns the number of rows the statement changed."""

    @abstractmethod
    async def execute_if_free(self, sql: str, params: Params = ()) -> int:
        """Like `execute`, but 0 when a row has the unique value already, also one that
        another transaction is writing. A block it is part of goes on."""

    @abstractmethod
    async def execute_many(self, sql: str, rows: Iterable[Params]) -> None: ...

    @abstractmethod
    async def execute_returning(self, sql: str, params: Params = ()) -> list[Row]:
        """A write with a RETURNING clause; the rows come in no particular order."""

    @abstractmethod
    async def fetch_one(self, sql: str, params: Params = ()) -> Row | None: ...

    @abstractmethod
    async def fetch_all(self, sql: str, params: Params = ()) -> list[Row]: ...

    @abstractmethod
    async def now(self) -> datetime:
        """The clock of the database, which every process shares: `app_now()`."""

    @abstractmethod
    async def transaction(self, statements: Sequence[tuple[str, Params]]) -> None:
        """Runs the statements as one unit: all of them take effect or none does."""

    @abstractmethod
    def atomic(self) -> AbstractAsyncContextManager[None]:
        """One unit across calls: every write the task makes inside the block takes
        effect when the block ends, or none does if it is left by an exception or a
        cancellation. Reads inside see the writes so far.

        The block belongs to the task that opened it. A task started inside is not
        part of it and does not see its writes. Other tasks do not wait for the block,
        except on SQLite, which has one connection; nothing inside may therefore wait
        for another task that uses the database. A constraint error inside ends the
        block: PostgreSQL refuses every later statement, so the error is not caught
        there. Blocks do not nest."""

    @abstractmethod
    async def attempt[T](self, work: Callable[[], Awaitable[T]]) -> OnSuccess[T]:
        """Does the work, and reports a failure of the database as `FAILED`. Any other
        exception is a fault of the program and goes on."""

    @abstractmethod
    async def server_state(self) -> ServerState:
        """Asks the server. A connection to one that has become read-only is given up,
        so that the next statement can reach the one that took its place."""

    @abstractmethod
    async def login(self) -> Login: ...

    @abstractmethod
    async def confirms_commits(self) -> bool:
        """Commits something that no table shows, and says whether the server confirmed
        it within seconds. With its synchronous standby away a server answers every
        read and confirms nothing."""

    @abstractmethod
    async def migrate(self, directory: Path) -> OnSuccess[list[str]]:
        """Applies every `*.sql` file not yet recorded, in name order, each in its own
        transaction unless its first line says otherwise; returns the names applied.
        Safe to run from several processes."""


_TAKEN = (sqlite3.SQLITE_CONSTRAINT_UNIQUE, sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY)


class SqliteDatabase(ImplementsDatabase):
    __slots__ = (
        "_atomic_task",
        "_clock",
        "_connection",
        "_lock",
        "_opening",
        "_path",
    )

    def __init__(self, path: str, *, clock: ImplementsClock | None = None) -> None:
        self._path = path
        self._clock = system_clock.default() if clock is None else clock
        self._connection: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._opening = asyncio.Lock()
        # The task inside an `atomic` block; it holds the lock until the block ends.
        self._atomic_task: asyncio.Task[object] | None = None

    @property
    @override
    def dialect(self) -> Dialect:
        return SQLITE

    @override
    async def connect(self) -> None:
        # Tasks that all come first would each open a connection, and only the last
        # would ever be closed.
        async with self._opening:
            if self._connection is None:
                self._connection = await self._open()

    async def _open(self) -> aiosqlite.Connection:
        await asyncio.to_thread(
            lambda: Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        )

        connection = await aiosqlite.connect(self._path)
        is_ready = False

        try:
            connection.row_factory = sqlite3.Row
            await connection.execute("PRAGMA busy_timeout = 5000")
            await _switch_to_write_ahead_log(connection)
            await connection.execute("PRAGMA foreign_keys = ON")
            await connection.create_function("app_now", 0, self._now_text)
            await connection.create_function("app_now_plus", 1, self._now_text)
            is_ready = True
        finally:
            # NOTE: An open connection has a worker thread, and a thread that is
            # left running keeps the process from ending.
            if not is_ready:
                await connection.close()

        logger.debug("Connected to the SQLite database.", extra={"path": self._path})

        return connection

    @override
    async def close(self) -> None:
        if self._connection is None:
            return

        await self._connection.close()
        self._connection = None

    @override
    async def execute(self, sql: str, params: Params = ()) -> int:
        async with self._write() as connection:
            cursor = await connection.execute(sql, tuple(params))

        return cursor.rowcount

    @override
    async def execute_if_free(self, sql: str, params: Params = ()) -> int:
        try:
            return await self.execute(sql, params)
        except sqlite3.IntegrityError as error:
            if error.sqlite_errorcode not in _TAKEN:
                raise

            return 0

    @override
    async def execute_many(self, sql: str, rows: Iterable[Params]) -> None:
        async with self._write() as connection:
            await connection.executemany(sql, [tuple(row) for row in rows])

    @override
    async def execute_returning(self, sql: str, params: Params = ()) -> list[Row]:
        async with self._write() as connection:
            rows = await connection.execute_fetchall(sql, tuple(params))

        return [_to_mapping(row) for row in rows]

    @override
    async def fetch_one(self, sql: str, params: Params = ()) -> Row | None:
        rows = await self.fetch_all(sql, params)

        return rows[0] if rows else None

    @override
    async def fetch_all(self, sql: str, params: Params = ()) -> list[Row]:
        # NOTE: In one step on the thread of the connection. A task that is cancelled
        # between two steps leaves a cursor open, and with it the state of the file that
        # it reads, on which no later write is allowed.
        async with self._locked() as connection:
            rows = await connection.execute_fetchall(sql, tuple(params))

        return [_to_mapping(row) for row in rows]

    @override
    async def now(self) -> datetime:
        return self._clock.now()

    @override
    async def transaction(self, statements: Sequence[tuple[str, Params]]) -> None:
        async with self._write() as connection:
            if not self._in_atomic():
                await connection.execute("BEGIN IMMEDIATE")

            for sql, params in statements:
                await connection.execute(sql, tuple(params))

    @override
    @asynccontextmanager
    async def atomic(self) -> AsyncGenerator[None]:
        async with self._write() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            self._atomic_task = asyncio.current_task()

            try:
                yield
            finally:
                self._atomic_task = None

    @override
    async def attempt[T](self, work: Callable[[], Awaitable[T]]) -> OnSuccess[T]:
        try:
            return await work()
        except sqlite3.Error, OSError:
            logger.exception("SQLite failed during a unit of work.")

            return DatabaseError.FAILED

    @override
    async def server_state(self) -> ServerState:
        await self.fetch_one("SELECT 1")

        return ServerState(is_writable=True, replicates_synchronously=False)

    @override
    async def login(self) -> Login:
        """A file has no roles, and one connection."""

        return Login(
            role="",
            is_superuser=False,
            has_rights_of=frozenset(),
            belongs_to=frozenset(),
            connections=1,
        )

    @override
    async def confirms_commits(self) -> bool:
        """There is no other server to wait for."""

        return True

    @override
    async def migrate(self, directory: Path) -> OnSuccess[list[str]]:
        connection = await self._connected()
        paths = await asyncio.to_thread(lambda: sorted(directory.glob("*.sql")))
        applied: list[str] = []

        async with self._lock:
            await connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, "
                "applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
            )

            await connection.commit()

            for path in paths:
                script = await asyncio.to_thread(path.read_text, encoding="utf-8")
                outcome = await _apply_migration(connection, path.name, script)

                if is_error(outcome):
                    return outcome

                if outcome:
                    applied.append(path.name)

        if applied:
            logger.info("Applied database migrations.", extra={"names": applied})

        return applied

    def _now_text(self, seconds: float = 0.0) -> str:
        """Runs on the thread of the connection."""

        return to_iso(self._clock.now() + timedelta(seconds=seconds))

    @asynccontextmanager
    async def _write(self) -> AsyncGenerator[aiosqlite.Connection]:
        """One write under the lock: committed when the block completes, rolled back
        when it fails or is cancelled. A failed statement would otherwise leave its
        transaction open, blocking other processes until the next unrelated write
        committed whatever it had half done. Inside the task's own `atomic` block
        the write joins that block, which commits or rolls back at its end."""

        if self._in_atomic():
            yield await self._connected()

            return

        connection = await self._connected()

        async with self._lock:
            committed = False

            try:
                yield connection
                await connection.commit()
                committed = True
            finally:
                if not committed:
                    await connection.rollback()

    @asynccontextmanager
    async def _locked(self) -> AsyncGenerator[aiosqlite.Connection]:
        connection = await self._connected()

        if self._in_atomic():
            yield connection

            return

        async with self._lock:
            yield connection

    def _in_atomic(self) -> bool:
        return (
            self._atomic_task is not None
            and self._atomic_task is asyncio.current_task()
        )

    async def _connected(self) -> aiosqlite.Connection:
        if self._connection is None:
            await self.connect()

        assert self._connection is not None

        return self._connection


def _to_mapping(row: sqlite3.Row) -> Row:
    return {key: row[key] for key in row.keys()}  # noqa: SIM118


def _has_sql(text: str) -> bool:
    lines = (line.strip() for line in text.splitlines())

    return any(line != "" and not line.startswith("--") for line in lines)


def _statements(script: str) -> OnSuccess[list[str]]:
    """Splits a migration file into complete statements, so they can run inside one
    transaction; `executescript` would commit before starting. SQL left over after the
    last `;` is an error, not something to skip and record as applied."""

    statements: list[str] = []
    buffer = ""

    for line in script.splitlines(keepends=True):
        buffer += line

        if sqlite3.complete_statement(buffer):
            statements.append(buffer.strip())
            buffer = ""

    if _has_sql(buffer):
        return DatabaseError.MIGRATION_FAILED

    return [statement for statement in statements if statement != ""]


async def _switch_to_write_ahead_log(connection: aiosqlite.Connection) -> None:
    """Two processes that start on one new file both ask for the switch. SQLite
    refuses the second at once with "database is locked", whatever the busy timeout
    says, so the statement is asked again until it is granted or the patience runs
    out."""

    give_up_at = time.monotonic() + _SET_UP_PATIENCE_SECONDS

    while True:
        try:
            await connection.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError:
            if time.monotonic() >= give_up_at:
                raise

            await asyncio.sleep(_SET_UP_RETRY_SECONDS)
        else:
            return


async def _apply_migration(
    connection: aiosqlite.Connection, name: str, script: str
) -> OnSuccess[bool]:
    """Checks and records the migration inside an immediate transaction, so a second
    process waits and then finds it recorded; a failing statement rolls the whole
    file back."""

    statements = _statements(script)

    if is_error(statements):
        logger.error(
            "Database migration has an unterminated statement.",
            extra={"migration": name},
        )

        return statements

    await connection.execute("BEGIN IMMEDIATE")

    async with connection.execute(
        "SELECT 1 FROM schema_migrations WHERE name = ?", (name,)
    ) as cursor:
        recorded = await cursor.fetchone() is not None

    if recorded:
        await connection.rollback()

        return False

    try:
        for statement in statements:
            await connection.execute(statement)

        await connection.execute(
            "INSERT INTO schema_migrations (name) VALUES (?)", (name,)
        )
    except sqlite3.Error:
        logger.exception("Database migration failed.", extra={"migration": name})
        await connection.rollback()

        return DatabaseError.MIGRATION_FAILED

    await connection.commit()

    return True
