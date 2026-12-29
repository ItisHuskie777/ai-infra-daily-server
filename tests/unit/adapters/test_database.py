"""Differential and fault-based tests for the SQLite adapter.

The migration splitter must cut a script exactly where SQLite itself would, so the
oracle is SQLite: a generated script run statement by statement must leave the same
database as the script run whole. Atomicity (a migration file, a transaction and a
batch each apply completely or not at all) is tested by placing a failing statement
after one that succeeds and reading the database afterwards.
"""

import asyncio
import sqlite3
import threading
from collections.abc import AsyncGenerator
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import override

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app import settings
from app.adapters import database
from app.adapters.clock import ImplementsClock
from app.adapters.database import DatabaseError
from app.adapters.database import SqliteDatabase
from tests.instrumentation import logs

_MIGRATIONS = settings.MIGRATIONS_DIRECTORY / "sqlite"
COMMENTS = st.sampled_from(["-- a note", "--", "-- text; with a semicolon", ""])
TAILS = st.sampled_from(
    [
        "CREATE TABLE unfinished (v TEXT",
        "INSERT INTO t0 VALUES ('never closed;",
        "SELECT 1",
        "-- note\nDROP TABLE t0",
    ]
)


@st.composite
def scripts(draw: st.DrawFn) -> str:
    """Statements that each end a line, with comments and blank lines between them
    and with semicolons and line breaks inside string literals."""

    count = draw(st.integers(0, 5))
    lines: list[str] = []

    for index in range(count):
        lines.append(draw(COMMENTS))
        lines.append(f"CREATE TABLE t{index} (v TEXT);")
        value = draw(st.sampled_from(["plain", "a;b", "line\nbreak;", "it''s", "--x"]))
        layout = draw(st.sampled_from(["{}", "  {}  ", "{} -- trailing note"]))
        lines.append(layout.format(f"INSERT INTO t{index}\n  VALUES ('{value}');"))

    lines.append(draw(COMMENTS))

    return "\n".join(lines)


def dump(statements: list[str] | None, script: str) -> list[str]:
    connection = sqlite3.connect(":memory:")

    if statements is None:
        connection.executescript(script)
    else:
        for statement in statements:
            connection.execute(statement)

    connection.commit()

    return list(connection.iterdump())


def write(directory: Path, name: str, script: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(script, encoding="utf-8")


async def tables(db: SqliteDatabase) -> set[str]:
    rows = await db.fetch_all("SELECT name FROM sqlite_master WHERE type = 'table'")

    return {str(row["name"]) for row in rows}


async def applied(db: SqliteDatabase) -> list[str]:
    rows = await db.fetch_all("SELECT name FROM schema_migrations ORDER BY name")

    return [str(row["name"]) for row in rows]


@pytest.fixture
async def db(tmp_path: Path) -> AsyncGenerator[SqliteDatabase]:
    opened = SqliteDatabase(str(tmp_path / "data" / "test.sqlite"))
    await opened.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")

    yield opened

    await opened.close()


class TestStatements:
    @given(script=scripts())
    def test_the_split_statements_do_what_the_whole_script_does(
        self, script: str
    ) -> None:
        statements = database._statements(script)

        assert isinstance(statements, list)
        assert dump(statements, script) == dump(None, script)
        assert all(sqlite3.complete_statement(statement) for statement in statements)

    @given(script=scripts(), tail=TAILS)
    def test_sql_after_the_last_semicolon_is_an_error(
        self, script: str, tail: str
    ) -> None:
        statements = database._statements(f"{script}\n{tail}")

        assert statements is DatabaseError.MIGRATION_FAILED

    @pytest.mark.parametrize(
        ("script", "statements"),
        [
            ("", []),
            ("\n\n  \n", []),
            ("-- only a note\n", []),
            ("CREATE TABLE a (v);", ["CREATE TABLE a (v);"]),
            ("CREATE TABLE a (v);\n-- closing note\n\n", ["CREATE TABLE a (v);"]),
            (
                "CREATE TABLE a (\n  v TEXT\n);\nCREATE TABLE b (v);",
                ["CREATE TABLE a (\n  v TEXT\n);", "CREATE TABLE b (v);"],
            ),
            (
                "CREATE TABLE a (v); CREATE TABLE b (v);",
                ["CREATE TABLE a (v); CREATE TABLE b (v);"],
            ),
            ("INSERT INTO a VALUES ('x;\ny');", ["INSERT INTO a VALUES ('x;\ny');"]),
        ],
    )
    def test_examples(self, script: str, statements: list[str]) -> None:
        assert database._statements(script) == statements

    def test_the_migrations_of_the_service_split_without_an_error(self) -> None:
        for path in sorted(_MIGRATIONS.glob("*.sql")):
            script = path.read_text(encoding="utf-8")
            statements = database._statements(script)

            assert isinstance(statements, list), path.name
            assert len(statements) > 0 or path.name == "0002_grants.sql"


class TestMigrate:
    async def test_every_migration_is_applied_once_in_name_order(
        self, tmp_path: Path
    ) -> None:
        db = SqliteDatabase(str(tmp_path / "service.sqlite"))

        names = sorted(path.name for path in _MIGRATIONS.glob("*.sql"))

        first = await db.migrate(_MIGRATIONS)
        second = await db.migrate(_MIGRATIONS)

        assert first == names
        assert second == []
        assert await applied(db) == names
        assert {"items", "editions", "deliveries", "leases"} <= await tables(db)
        await db.close()

    async def test_a_second_process_finds_the_migrations_recorded(
        self, tmp_path: Path
    ) -> None:
        path = str(tmp_path / "service.sqlite")
        first, second = SqliteDatabase(path), SqliteDatabase(path)
        await first.migrate(_MIGRATIONS)

        assert await second.migrate(_MIGRATIONS) == []
        await first.close()
        await second.close()

    async def test_files_are_applied_in_name_order_and_other_files_are_ignored(
        self, tmp_path: Path, db: SqliteDatabase
    ) -> None:
        directory = tmp_path / "migrations"
        write(directory, "0010_third.sql", "INSERT INTO seen VALUES ('third');")
        write(directory, "0002_second.sql", "INSERT INTO seen VALUES ('second');")
        write(directory, "0001_first.sql", "CREATE TABLE seen (name TEXT);")
        write(directory, "notes.txt", "CREATE TABLE never (v);")

        names = await db.migrate(directory)
        rows = await db.fetch_all("SELECT name FROM seen ORDER BY rowid")

        assert names == ["0001_first.sql", "0002_second.sql", "0010_third.sql"]
        assert [row["name"] for row in rows] == ["second", "third"]
        assert "never" not in await tables(db)

    async def test_an_empty_directory_applies_nothing(
        self, tmp_path: Path, db: SqliteDatabase
    ) -> None:
        (tmp_path / "empty").mkdir()

        assert await db.migrate(tmp_path / "empty") == []
        assert await applied(db) == []

    async def test_a_failing_file_is_rolled_back_whole_and_not_recorded(
        self, tmp_path: Path, db: SqliteDatabase
    ) -> None:
        directory = tmp_path / "migrations"
        write(directory, "0001_ok.sql", "CREATE TABLE kept (v TEXT);")

        write(
            directory,
            "0002_bad.sql",
            "CREATE TABLE half (v TEXT);\n"
            "INSERT INTO notes (id, body) VALUES (1, 'half');\n"
            "INSERT INTO missing VALUES (1);",
        )

        write(directory, "0003_later.sql", "CREATE TABLE later (v TEXT);")

        outcome = await db.migrate(directory)

        assert outcome is DatabaseError.MIGRATION_FAILED
        assert await applied(db) == ["0001_ok.sql"]
        assert await tables(db) >= {"kept"}
        assert not {"half", "later"} & await tables(db)
        assert await db.fetch_all("SELECT * FROM notes") == []

    async def test_a_repaired_file_is_applied_by_the_next_run(
        self, tmp_path: Path, db: SqliteDatabase
    ) -> None:
        directory = tmp_path / "migrations"
        write(directory, "0001_ok.sql", "CREATE TABLE kept (v TEXT);")
        write(directory, "0002_bad.sql", "INSERT INTO missing VALUES (1);")
        await db.migrate(directory)
        write(directory, "0002_bad.sql", "CREATE TABLE repaired (v TEXT);")

        assert await db.migrate(directory) == ["0002_bad.sql"]
        assert "repaired" in await tables(db)
        # A write after the failed migration works: no transaction was left open.
        assert await db.execute("INSERT INTO notes (body) VALUES ('after')") == 1

    async def test_a_file_with_an_unterminated_statement_is_not_applied(
        self, tmp_path: Path, db: SqliteDatabase
    ) -> None:
        directory = tmp_path / "migrations"

        write(
            directory,
            "0001_cut.sql",
            "CREATE TABLE first_half (v TEXT);\nCREATE TABLE second_half (v TEXT",
        )

        assert await db.migrate(directory) is DatabaseError.MIGRATION_FAILED
        assert await applied(db) == []
        assert "first_half" not in await tables(db)

    def test_the_error_names_its_service(self) -> None:
        assert DatabaseError.MIGRATION_FAILED.service() == "database"


class TestWrites:
    async def test_execute_returns_the_number_of_rows_changed(
        self, db: SqliteDatabase
    ) -> None:
        await db.execute_many(
            "INSERT INTO notes (id, body) VALUES (?, ?)", [(1, "a"), (2, "b"), (3, "c")]
        )

        assert await db.execute("UPDATE notes SET body = 'z' WHERE id > ?", (1,)) == 2
        assert await db.execute("DELETE FROM notes WHERE id = 99") == 0

    async def test_fetch_one_gives_a_mapping_or_nothing(
        self, db: SqliteDatabase
    ) -> None:
        await db.execute("INSERT INTO notes (id, body) VALUES (1, 'a')")

        assert await db.fetch_one("SELECT id, body FROM notes") == {
            "id": 1,
            "body": "a",
        }

        assert await db.fetch_one("SELECT * FROM notes WHERE id = ?", (2,)) is None
        assert await db.fetch_all("SELECT id FROM notes WHERE id = 2") == []

    async def test_a_failed_statement_leaves_nothing_behind(
        self, db: SqliteDatabase
    ) -> None:
        await db.execute("INSERT INTO notes (id, body) VALUES (1, 'kept')")

        with pytest.raises(sqlite3.IntegrityError):
            await db.execute("INSERT INTO notes (id, body) VALUES (1, 'clash')")

        assert await db.execute("INSERT INTO notes (id, body) VALUES (2, 'next')") == 1

        assert [
            row["body"] for row in await db.fetch_all("SELECT body FROM notes")
        ] == [
            "kept",
            "next",
        ]

    async def test_a_batch_with_one_bad_row_stores_no_row(
        self, db: SqliteDatabase
    ) -> None:
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute_many(
                "INSERT INTO notes (id, body) VALUES (?, ?)",
                [(1, "a"), (2, "b"), (1, "clash")],
            )

        assert await db.fetch_all("SELECT * FROM notes") == []

    async def test_a_transaction_takes_effect_completely(
        self, db: SqliteDatabase
    ) -> None:
        await db.transaction(
            [
                ("INSERT INTO notes (id, body) VALUES (?, ?)", (1, "a")),
                ("INSERT INTO notes (id, body) VALUES (?, ?)", (2, "b")),
                ("UPDATE notes SET body = ? WHERE id = ?", ("c", 1)),
            ]
        )

        rows = await db.fetch_all("SELECT id, body FROM notes ORDER BY id")

        assert rows == [{"id": 1, "body": "c"}, {"id": 2, "body": "b"}]

    @pytest.mark.parametrize("failing_position", [0, 1, 2])
    async def test_a_transaction_with_a_failing_statement_changes_nothing(
        self, db: SqliteDatabase, failing_position: int
    ) -> None:
        await db.execute("INSERT INTO notes (id, body) VALUES (9, 'before')")

        statements: list[tuple[str, tuple[object, ...]]] = [
            ("INSERT INTO notes (id, body) VALUES (?, ?)", (1, "a")),
            ("UPDATE notes SET body = ? WHERE id = ?", ("changed", 9)),
        ]

        statements.insert(
            failing_position,
            ("INSERT INTO notes (id, body) VALUES (?, ?)", (9, "clash")),
        )

        with pytest.raises(sqlite3.IntegrityError):
            await db.transaction(statements)

        assert await db.fetch_all("SELECT id, body FROM notes") == [
            {"id": 9, "body": "before"}
        ]

        assert await db.execute("INSERT INTO notes (id, body) VALUES (2, 'next')") == 1

    async def test_an_empty_transaction_is_allowed(self, db: SqliteDatabase) -> None:
        await db.transaction([])

        assert await db.fetch_all("SELECT * FROM notes") == []

    async def test_foreign_keys_are_enforced(self, db: SqliteDatabase) -> None:
        await db.execute(
            "CREATE TABLE replies (note_id INTEGER NOT NULL REFERENCES notes(id))"
        )

        with pytest.raises(sqlite3.IntegrityError):
            await db.execute("INSERT INTO replies (note_id) VALUES (404)")


async def _bodies(db: SqliteDatabase) -> list[object]:
    return [row["body"] for row in await db.fetch_all("SELECT body FROM notes")]


class TestAtomic:
    """Separate calls inside one `atomic` block are one unit, which `transaction`
    gives only to statements known in advance."""

    async def test_the_writes_of_a_block_take_effect_together(
        self, db: SqliteDatabase
    ) -> None:
        async with db.atomic():
            await db.execute("INSERT INTO notes (id, body) VALUES (1, 'a')")

            await db.execute_many(
                "INSERT INTO notes (id, body) VALUES (?, ?)", [(2, "b"), (3, "c")]
            )

            await db.transaction([("UPDATE notes SET body = ? WHERE id = ?", ("d", 1))])

        assert await _bodies(db) == ["d", "b", "c"]

    async def test_a_read_inside_the_block_sees_its_writes(
        self, db: SqliteDatabase
    ) -> None:
        async with db.atomic():
            await db.execute("INSERT INTO notes (id, body) VALUES (1, 'a')")
            one = await db.fetch_one("SELECT body FROM notes WHERE id = 1")
            every = await db.fetch_all("SELECT body FROM notes")

        assert one == {"body": "a"}
        assert every == [{"body": "a"}]

    @pytest.mark.parametrize("failing", [1, 2, 3])
    async def test_a_block_left_by_an_exception_changes_nothing(
        self, db: SqliteDatabase, failing: int
    ) -> None:
        await db.execute("INSERT INTO notes (id, body) VALUES (9, 'before')")

        writes = [
            "INSERT INTO notes (id, body) VALUES (1, 'a')",
            "UPDATE notes SET body = 'changed' WHERE id = 9",
            "INSERT INTO notes (id, body) VALUES (2, 'b')",
        ]

        writes[failing - 1] = "INSERT INTO notes (id, body) VALUES (9, 'clash')"

        with pytest.raises(sqlite3.IntegrityError):
            async with db.atomic():
                for write in writes:
                    await db.execute(write)

        assert await _bodies(db) == ["before"]
        # The connection is usable again and the next write is its own unit.
        assert await db.execute("INSERT INTO notes (id, body) VALUES (3, 'next')") == 1
        assert await _bodies(db) == ["next", "before"]

    async def test_a_block_that_is_cancelled_changes_nothing(
        self, db: SqliteDatabase
    ) -> None:
        inside = asyncio.Event()

        async def write_and_wait() -> None:
            async with db.atomic():
                await db.execute("INSERT INTO notes (id, body) VALUES (1, 'a')")
                inside.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(write_and_wait())
        await inside.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert await _bodies(db) == []

    async def test_another_task_waits_for_the_block_and_then_sees_all_of_it(
        self, db: SqliteDatabase
    ) -> None:
        inside = asyncio.Event()
        finish = asyncio.Event()
        seen: list[list[object]] = []

        async def two_writes() -> None:
            async with db.atomic():
                await db.execute("INSERT INTO notes (id, body) VALUES (1, 'a')")
                inside.set()
                await finish.wait()
                await db.execute("INSERT INTO notes (id, body) VALUES (2, 'b')")

        async def read() -> None:
            seen.append(await _bodies(db))

        async def write() -> None:
            await db.execute("INSERT INTO notes (id, body) VALUES (3, 'c')")

        block = asyncio.create_task(two_writes())
        await inside.wait()
        others = [asyncio.create_task(read()), asyncio.create_task(write())]
        await asyncio.sleep(0.05)  # smell: time for the others to run if they could
        waiting = [other.done() for other in others]
        finish.set()
        await asyncio.gather(block, *others)

        assert waiting == [False, False]
        assert seen == [["a", "b"]]
        assert await _bodies(db) == ["a", "b", "c"]

    async def test_a_write_after_the_block_is_not_part_of_it(
        self, db: SqliteDatabase
    ) -> None:
        async with db.atomic():
            await db.execute("INSERT INTO notes (id, body) VALUES (1, 'a')")

        with pytest.raises(sqlite3.IntegrityError):
            await db.transaction(
                [
                    ("INSERT INTO notes (id, body) VALUES (2, 'b')", ()),
                    ("INSERT INTO notes (id, body) VALUES (1, 'clash')", ()),
                ]
            )

        assert await _bodies(db) == ["a"]


class _HoldingClock(ImplementsClock):
    """Holds the statement that asks for the time until it may go on."""

    def __init__(self) -> None:
        self.was_asked = threading.Event()
        self.may_go_on = threading.Event()

    @override
    def now(self) -> datetime:
        self.was_asked.set()
        self.may_go_on.wait(30)

        return datetime(2026, 1, 1, tzinfo=UTC)


class TestConnection:
    async def test_the_folder_of_the_database_is_created(self, tmp_path: Path) -> None:
        db = SqliteDatabase(str(tmp_path / "a" / "b" / "c.sqlite"))

        await db.connect()

        assert (tmp_path / "a" / "b" / "c.sqlite").exists()
        await db.close()

    async def test_connecting_twice_keeps_the_connection_and_closing_twice_is_safe(
        self, db: SqliteDatabase
    ) -> None:
        await db.connect()
        await db.execute("INSERT INTO notes (id, body) VALUES (1, 'a')")
        await db.connect()

        assert await db.fetch_one("SELECT body FROM notes") == {"body": "a"}
        await db.close()
        await db.close()

    async def test_a_closed_database_opens_again_on_the_next_call(
        self, db: SqliteDatabase
    ) -> None:
        await db.execute("INSERT INTO notes (id, body) VALUES (1, 'a')")
        await db.close()

        assert await db.fetch_one("SELECT body FROM notes") == {"body": "a"}

    async def test_the_journal_is_write_ahead(self, db: SqliteDatabase) -> None:
        assert await db.fetch_one("PRAGMA journal_mode") == {"journal_mode": "wal"}
        assert await db.fetch_one("PRAGMA foreign_keys") == {"foreign_keys": 1}
        assert await db.fetch_one("PRAGMA busy_timeout") == {"timeout": 5000}

    async def test_two_connections_see_each_others_committed_writes(
        self, tmp_path: Path, db: SqliteDatabase
    ) -> None:
        other = SqliteDatabase(str(tmp_path / "data" / "test.sqlite"))
        await db.execute("INSERT INTO notes (id, body) VALUES (1, 'from first')")
        await other.execute("INSERT INTO notes (id, body) VALUES (2, 'from second')")

        assert len(await db.fetch_all("SELECT * FROM notes")) == 2
        assert len(await other.fetch_all("SELECT * FROM notes")) == 2
        await other.close()

    async def test_a_cancelled_read_does_not_stop_the_next_write(
        self, tmp_path: Path
    ) -> None:
        path = str(tmp_path / "shared.sqlite")
        clock = _HoldingClock()
        reader = SqliteDatabase(path, clock=clock)
        other = SqliteDatabase(path)
        await reader.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        await reader.execute_many("INSERT INTO notes VALUES (?, 'a')", [(1,), (2,)])

        read = asyncio.create_task(
            reader.fetch_all("SELECT body, app_now() AS read_at FROM notes")
        )

        # The first row is being read, on the thread of the connection.
        assert await asyncio.to_thread(clock.was_asked.wait, 30)
        read.cancel()

        with pytest.raises(asyncio.CancelledError):
            await read

        clock.may_go_on.set()
        await other.execute("UPDATE notes SET body = 'b' WHERE id = 1")
        await reader.execute("UPDATE notes SET body = 'c' WHERE id = 2")

        assert await other.fetch_all("SELECT body FROM notes ORDER BY id") == [
            {"body": "b"},
            {"body": "c"},
        ]

        await reader.close()
        await other.close()


@pytest.fixture
async def opened(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[list[object]]:
    """Every connection the adapter opens during the test. One that the adapter left
    open is closed here: its worker thread would keep the test process from ending."""

    connections: list[object] = []
    connect = database.aiosqlite.connect

    def recording(path: str) -> object:
        connection = connect(path)
        connections.append(connection)

        return connection

    monkeypatch.setattr(database.aiosqlite, "connect", recording)

    yield connections

    for connection in connections:
        if _works(connection):
            await connection.close()  # type: ignore[attr-defined]


def _works(connection: object) -> bool:
    """Whether the worker thread of an aiosqlite connection is still running."""

    return bool(connection._thread.is_alive())  # type: ignore[attr-defined]


@pytest.mark.requirement("S1b")
class TestConnectingAtTheSameMoment:
    """Two processes of the service can start on one new database file together: the
    API and the hourly command of a first deployment. Each connection of the adapter
    works on a thread of its own, so several adapters in one test meet in SQLite as
    processes do."""

    @staticmethod
    async def _rounds(tmp_path: Path) -> list[BaseException]:
        refused: list[BaseException] = []

        for round_ in range(60):
            path = str(tmp_path / f"{round_}.sqlite")
            adapters = [SqliteDatabase(path) for _ in range(4)]

            outcomes = await asyncio.gather(
                *(adapter.connect() for adapter in adapters), return_exceptions=True
            )

            refused.extend(o for o in outcomes if isinstance(o, BaseException))

            for adapter in adapters:
                await adapter.close()

        return refused

    async def test_every_connection_to_a_new_file_succeeds(
        self, tmp_path: Path, opened: list[object]
    ) -> None:
        assert await self._rounds(tmp_path) == []
        assert len(opened) == 240

    async def test_tasks_that_all_come_first_share_one_connection(
        self, tmp_path: Path, opened: list[object]
    ) -> None:
        """The loops of a worker do. Each connection that is not remembered would keep
        its thread, and with it the process."""

        adapter = SqliteDatabase(str(tmp_path / "first.sqlite"))

        found = await asyncio.gather(
            *(adapter.fetch_one("SELECT 1 AS a") for _ in range(5))
        )

        await adapter.close()

        assert found == [{"a": 1}] * 5
        assert [_works(connection) for connection in opened] == [False]

    async def test_a_connection_that_cannot_be_set_up_is_closed(
        self, tmp_path: Path, opened: list[object], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Whatever refuses a statement of the set-up, the process must still be able
        to end: the worker thread of an open connection keeps it alive."""

        monkeypatch.setattr(database, "_SET_UP_PATIENCE_SECONDS", 0.0)
        blocker = sqlite3.connect(tmp_path / "held.sqlite")
        blocker.execute("PRAGMA locking_mode = EXCLUSIVE")
        blocker.execute("BEGIN EXCLUSIVE")

        try:
            with pytest.raises(sqlite3.OperationalError):
                await SqliteDatabase(str(tmp_path / "held.sqlite")).connect()
        finally:
            blocker.close()

        assert [_works(connection) for connection in opened] == [False]


class TestAttempt:
    async def test_a_refused_statement_is_reported_as_a_value(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        database = SqliteDatabase(str(tmp_path / "attempt.sqlite"))

        outcome = await database.attempt(lambda: database.execute("DROP TABLE none"))

        assert outcome is DatabaseError.FAILED

        assert await database.attempt(lambda: database.fetch_one("SELECT 1 AS a")) == {
            "a": 1
        }

        assert (
            logs.interface_record(caplog, "SQLite failed during a unit of work.") == {}
        )

        await database.close()
