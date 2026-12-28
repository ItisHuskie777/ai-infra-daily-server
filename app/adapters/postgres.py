import asyncio
import functools
import re
import time
from collections.abc import AsyncGenerator
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Sequence
from contextlib import asynccontextmanager
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import override

# The checker is right that the package has no types; this module alone uses it.
import asyncpg  # type: ignore[import-untyped]
from asyncpg.pool import PoolConnectionProxy  # type: ignore[import-untyped]
from asyncpg.transaction import Transaction  # type: ignore[import-untyped]

from app import logging
from app.adapters.database import DatabaseError
from app.adapters.database import Dialect
from app.adapters.database import ImplementsDatabase
from app.adapters.database import Params
from app.adapters.database import Row
from app.result import OnSuccess
from app.result import is_error
from app.timestamps import from_iso

type _Pool = asyncpg.Pool[asyncpg.Record]
type _Connection = PoolConnectionProxy[asyncpg.Record]

logger = logging.get_logger(__name__)

POSTGRES = Dialect(
    name="postgres",
    skip_locked="FOR UPDATE SKIP LOCKED",
    for_update="FOR UPDATE",
    has_arrays=True,
)

_CONNECT_TIMEOUT_SECONDS = 10.0
_CLOSE_PATIENCE_SECONDS = 10.0
# After a cancelled statement the server is asked to stop it, and after a failed block
# to roll back. A server that is alive does either in milliseconds.
_CLEAN_UP_PATIENCE_SECONDS = 1.0
_FIRST_DELAY_SECONDS = 0.1
_LONGEST_DELAY_SECONDS = 5.0
_ATTEMPTS = 3
# A migration may rewrite a large table, or wait for another process that does.
_MIGRATION_TIMEOUT_SECONDS = 3600.0
# Any number will do, as long as nothing else in the database locks the same one.
_MIGRATION_LOCK = 4_044_510_001
# What the server does for every connection of the service. A client whose machine is
# gone says no goodbye, and would keep its row locks for the two hours TCP waits.
_SESSION = {
    "idle_in_transaction_session_timeout": "30s",
    # Below the time a statement may take, so that the server says that it did nothing.
    "lock_timeout": "10s",
    "tcp_keepalives_idle": "30",
    "tcp_keepalives_interval": "10",
    "tcp_keepalives_count": "3",
}

# No connection was made, so whatever was asked has not begun.
_UNREACHABLE = (
    OSError,
    asyncpg.PostgresConnectionError,
    asyncpg.CannotConnectNowError,
    asyncpg.TooManyConnectionsError,
)
# The server undid the whole transaction, so the statement can be sent again.
_ABORTED = (
    asyncpg.DeadlockDetectedError,
    asyncpg.SerializationError,
    asyncpg.LockNotAvailableError,
)
# The connection broke under the statement. Whether a write took effect is then
# unknown, so only reads are sent again. A statement that ran out of time is not here.
_BROKEN = (
    ConnectionError,
    asyncpg.PostgresConnectionError,
    asyncpg.AdminShutdownError,
    asyncpg.CrashShutdownError,
    # The server has said goodbye on an idle connection that is not closed yet.
    asyncpg.InternalClientError,
)
_FAILED = (
    OSError,
    asyncpg.PostgresError,
    asyncpg.InterfaceError,
    asyncpg.InternalClientError,
)

_PLACEHOLDER_OR_OPAQUE = re.compile(
    r"""'(?:[^']|'')*'"""
    r"""|"[^"]*\""""
    r"""|--[^\n]*"""
    r"""|/\*.*?\*/"""
    r"""|\$(?P<tag>\w*)\$.*?\$(?P=tag)\$"""
    r"""|\?""",
    re.DOTALL,
)


@functools.lru_cache(maxsize=1024)
def translate(sql: str) -> str:
    """Numbers the `?` placeholders as `$1`, `$2` and so on. A question mark inside a
    literal, a quoted name or a comment stays as it is."""

    count = 0

    def numbered(match: re.Match[str]) -> str:
        nonlocal count

        if match[0] != "?":
            return match[0]

        count += 1

        return f"${count}"

    return _PLACEHOLDER_OR_OPAQUE.sub(numbered, sql)


class PostgresDatabase(ImplementsDatabase):
    __slots__ = (
        "_blocks",
        "_command_timeout",
        "_opening",
        "_patience",
        "_pool",
        "_pool_max",
        "_pool_min",
        "_url",
    )

    def __init__(
        self,
        url: str,
        *,
        pool_min: int = 1,
        pool_max: int = 10,
        command_timeout_seconds: float = 30.0,
        reconnect_patience_seconds: float = 30.0,
    ) -> None:
        self._url = url
        self._pool_min = pool_min
        self._pool_max = pool_max
        self._command_timeout = command_timeout_seconds
        self._patience = reconnect_patience_seconds
        self._pool: _Pool | None = None
        self._opening = asyncio.Lock()
        # The connection of each task that is inside an `atomic` block.
        self._blocks: dict[asyncio.Task[object], _Connection] = {}

    @property
    @override
    def dialect(self) -> Dialect:
        return POSTGRES

    @property
    def open_connections(self) -> int:
        return 0 if self._pool is None else self._pool.get_size()

    @property
    def connections_in_use(self) -> int:
        pool = self._pool

        return 0 if pool is None else pool.get_size() - pool.get_idle_size()

    @override
    async def connect(self) -> None:
        pool, connection = await self._acquire()
        await _release(pool, connection)

    @override
    async def close(self) -> None:
        pool, self._pool = self._pool, None

        if pool is None:
            return

        try:
            await asyncio.wait_for(pool.close(), _CLOSE_PATIENCE_SECONDS)
        except TimeoutError:
            logger.warning("Database connections were still in use at closing.")

    @override
    async def execute(self, sql: str, params: Params = ()) -> int:
        status = await self._run(
            lambda connection: connection.execute(translate(sql), *_bindable(params)),
            again_after=_ABORTED,
        )

        return _changed_rows(status)

    @override
    async def execute_many(self, sql: str, rows: Iterable[Params]) -> None:
        bindable = [_bindable(row) for row in rows]

        await self._run(
            lambda connection: connection.executemany(translate(sql), bindable),
            again_after=_ABORTED,
        )

    @override
    async def execute_returning(self, sql: str, params: Params = ()) -> list[Row]:
        records = await self._run(
            lambda connection: connection.fetch(translate(sql), *_bindable(params)),
            again_after=_ABORTED,
        )

        return [dict(record) for record in records]

    @override
    async def fetch_one(self, sql: str, params: Params = ()) -> Row | None:
        record = await self._run(
            lambda connection: connection.fetchrow(translate(sql), *_bindable(params)),
            again_after=(*_ABORTED, *_BROKEN),
        )

        return None if record is None else dict(record)

    @override
    async def fetch_all(self, sql: str, params: Params = ()) -> list[Row]:
        records = await self._run(
            lambda connection: connection.fetch(translate(sql), *_bindable(params)),
            again_after=(*_ABORTED, *_BROKEN),
        )

        return [dict(record) for record in records]

    @override
    async def now(self) -> datetime:
        row = await self.fetch_one("SELECT app_now() AS now")
        assert row is not None

        return from_iso(row["now"])

    @override
    async def transaction(self, statements: Sequence[tuple[str, Params]]) -> None:
        async def run_all(connection: _Connection) -> None:
            async with connection.transaction():
                for sql, params in statements:
                    await connection.execute(translate(sql), *_bindable(params))

        await self._run(run_all, again_after=_ABORTED)

    @override
    @asynccontextmanager
    async def atomic(self) -> AsyncGenerator[None]:
        task = asyncio.current_task()
        assert task is not None
        block = self._blocks.get(task)

        if block is not None:
            # Blocks do not nest, and SQLite refuses it. Here a second connection
            # would let the writes that follow leave the outer block.
            async with _unit(block):
                yield

            return

        pool, connection = await self._acquire()

        try:
            async with _unit(connection):
                self._blocks[task] = connection

                try:
                    yield
                finally:
                    del self._blocks[task]
        finally:
            await _release(pool, connection)

    @override
    async def attempt[T](self, work: Callable[[], Awaitable[T]]) -> OnSuccess[T]:
        try:
            return await work()
        except _FAILED:
            logger.exception("PostgreSQL failed during a unit of work.")

            return DatabaseError.FAILED

    @override
    async def migrate(self, directory: Path) -> OnSuccess[list[str]]:
        paths = await asyncio.to_thread(lambda: sorted(directory.glob("*.sql")))
        applied: list[str] = []
        pool, connection = await self._acquire()

        try:
            await _create_record_of_migrations(connection)

            for path in paths:
                script = await asyncio.to_thread(path.read_text, encoding="utf-8")
                outcome = await _apply_migration(connection, path.name, script)

                if is_error(outcome):
                    return outcome

                if outcome:
                    applied.append(path.name)
        finally:
            await _release(pool, connection)

        if applied:
            logger.info("Applied database migrations.", extra={"names": applied})

        return applied

    async def _run[T](
        self,
        work: Callable[[_Connection], Awaitable[T]],
        *,
        again_after: tuple[type[Exception], ...],
    ) -> T:
        """Does the work on the connection of the task's own block, or else on one of
        the pool, where it is a unit of its own and is done again after an error that
        proves it changed nothing. A block is never repeated from here: only its
        owner knows what it had done before the statement that failed."""

        task = asyncio.current_task()
        block = None if task is None else self._blocks.get(task)

        if block is not None:
            return await work(block)

        attempt = 1

        while True:
            pool, connection = await self._acquire()

            try:
                return await work(connection)
            except again_after as error:
                if attempt == _ATTEMPTS:
                    raise

                # The text of the error can quote a value of the statement.
                logger.warning(
                    "A database statement failed; trying again.",
                    extra={"error": type(error).__name__, "attempt": attempt},
                )
            finally:
                await _release(pool, connection)

            await asyncio.sleep(_FIRST_DELAY_SECONDS * attempt)
            attempt += 1

    async def _acquire(self) -> tuple[_Pool, _Connection]:
        give_up_at = time.monotonic() + self._patience
        delay = _FIRST_DELAY_SECONDS

        while True:
            try:
                pool = await self._opened()

                return pool, await pool.acquire()
            except _UNREACHABLE:
                if time.monotonic() + delay > give_up_at:
                    raise

                logger.warning(
                    "The database cannot be reached; trying again.",
                    extra={"delay_seconds": delay},
                )

            await asyncio.sleep(delay)
            delay = min(delay * 2, _LONGEST_DELAY_SECONDS)

    async def _opened(self) -> _Pool:
        async with self._opening:
            if self._pool is None:
                self._pool = await asyncpg.create_pool(
                    self._url,
                    min_size=self._pool_min,
                    max_size=self._pool_max,
                    timeout=_CONNECT_TIMEOUT_SECONDS,
                    command_timeout=self._command_timeout,
                    init=_read_numeric_as_number,
                    server_settings=_SESSION,
                )

            return self._pool


async def _release(pool: _Pool, connection: _Connection) -> None:
    """asyncpg closes a connection that is not clean when the time is up, and the pool
    opens another in its place. The error stays here: the caller has a result, or an
    error of its own."""

    try:
        await pool.release(connection, timeout=_CLEAN_UP_PATIENCE_SECONDS)
    except _FAILED as error:
        logger.warning(
            "A database connection was closed: it could not be cleaned up.",
            extra={"error": type(error).__name__},
        )


@asynccontextmanager
async def _unit(connection: _Connection) -> AsyncGenerator[None]:
    """The transaction of asyncpg, which waits for a rollback as long as for any other
    statement."""

    transaction = connection.transaction()
    await transaction.start()
    is_done = False

    try:
        yield
        is_done = True
    finally:
        if not is_done:
            await _roll_back(connection, transaction)

    await transaction.commit()


async def _roll_back(connection: _Connection, transaction: Transaction) -> None:
    try:
        async with asyncio.timeout(_CLEAN_UP_PATIENCE_SECONDS):
            await transaction.rollback()
    except _FAILED:
        # The server rolls back when it sees that the connection is gone. The pool may
        # have taken this one back already.
        with suppress(asyncpg.InterfaceError):
            connection.terminate()


def _bindable(params: Params) -> tuple[object, ...]:
    """PostgreSQL refuses a text that holds the character NUL, which a fetched page
    can contain and SQLite stores."""

    return tuple(
        value.replace("\x00", "") if isinstance(value, str) else value
        for value in params
    )


def _changed_rows(status: str) -> int:
    """`UPDATE 3` and `INSERT 0 3` end with the count; `CREATE TABLE` has none."""

    count = status.rpartition(" ")[2]

    return int(count) if count.isdecimal() else 0


def _to_number(text: str) -> int | float:
    return float(text) if "." in text or "N" in text else int(text)


async def _read_numeric_as_number(connection: _Connection) -> None:
    """The sum of a BIGINT column is NUMERIC, which would arrive as a `Decimal`."""

    await connection.set_type_codec(
        "numeric",
        schema="pg_catalog",
        encoder=str,
        decoder=_to_number,
        format="text",
    )


async def _lock_migrations(connection: _Connection) -> None:
    """Held until the transaction ends, so a process that dies lets it go. A migration
    waits for another one, and for the locks of its own statements, however long."""

    await connection.execute("SET LOCAL lock_timeout = 0")

    await connection.execute(
        "SELECT pg_advisory_xact_lock($1)",
        _MIGRATION_LOCK,
        timeout=_MIGRATION_TIMEOUT_SECONDS,
    )


async def _create_record_of_migrations(connection: _Connection) -> None:
    async with connection.transaction():
        await _lock_migrations(connection)

        await connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        )


async def _apply_migration(
    connection: _Connection, name: str, script: str
) -> OnSuccess[bool]:
    """The file and its record are one transaction under the lock, so a second process
    waits and then finds the file recorded."""

    try:
        async with connection.transaction():
            await _lock_migrations(connection)

            recorded = await connection.fetchval(
                "SELECT 1 FROM schema_migrations WHERE name = $1", name
            )

            if recorded is not None:
                return False

            await connection.execute(script, timeout=_MIGRATION_TIMEOUT_SECONDS)

            await connection.execute(
                "INSERT INTO schema_migrations (name) VALUES ($1)", name
            )
    except asyncpg.PostgresError:
        logger.exception("PostgreSQL migration failed.", extra={"migration": name})

        return DatabaseError.MIGRATION_FAILED

    return True
