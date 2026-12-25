"""The read faults of `FaultyDatabase`. A fake that injects faults is test code that
other tests rest on, so what it does at a read is pinned here: which read fails, that
it fails once, and that the write faults are where they were."""

import pytest

from app.adapters.database import SqliteDatabase
from tests.fakes.database import FaultyDatabase
from tests.fakes.database import InjectedFault
from tests.fakes.database import ProcessKilled


@pytest.fixture
async def database() -> FaultyDatabase:
    faulty = FaultyDatabase(SqliteDatabase(":memory:"))
    await faulty.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    await faulty.execute("INSERT INTO notes (body) VALUES ('first')")
    faulty.writes = 0

    return faulty


class TestReadFaults:
    async def test_both_kinds_of_read_are_counted_and_writes_are_not(
        self, database: FaultyDatabase
    ) -> None:
        await database.fetch_one("SELECT body FROM notes")
        await database.fetch_all("SELECT body FROM notes")
        await database.execute("INSERT INTO notes (body) VALUES ('second')")

        assert (database.reads, database.writes) == (2, 1)

    async def test_the_chosen_read_fails_once_and_the_reads_around_it_pass(
        self, database: FaultyDatabase
    ) -> None:
        await database.fetch_one("SELECT body FROM notes")
        database.fail_read_at(2)

        first = await database.fetch_all("SELECT body FROM notes")

        with pytest.raises(InjectedFault, match="read 3 failed"):
            await database.fetch_one("SELECT body FROM notes")

        again = await database.fetch_one("SELECT body FROM notes")

        assert first == [{"body": "first"}]
        assert again == {"body": "first"}
        assert (database.reads, database.injected) == (4, 1)

    async def test_a_read_is_chosen_by_how_its_statement_starts(
        self, database: FaultyDatabase
    ) -> None:
        database.fail_read_on("SELECT id")

        passed = await database.fetch_one("SELECT body FROM notes")

        with pytest.raises(InjectedFault):
            await database.fetch_all("SELECT id FROM notes")

        assert passed == {"body": "first"}
        assert await database.fetch_all("SELECT id FROM notes") == [{"id": 1}]
        assert database.injected == 1

    async def test_a_failed_read_does_not_move_the_write_faults(
        self, database: FaultyDatabase
    ) -> None:
        database.fail_read_at(1)
        database.fail_at(2)

        with pytest.raises(InjectedFault, match="read 1 failed"):
            await database.fetch_one("SELECT body FROM notes")

        await database.execute("INSERT INTO notes (body) VALUES ('second')")

        with pytest.raises(InjectedFault, match="write 2 failed"):
            await database.execute("INSERT INTO notes (body) VALUES ('third')")

        assert len(await database.fetch_all("SELECT id FROM notes")) == 2

    async def test_reviving_drops_a_read_fault_that_was_not_reached(
        self, database: FaultyDatabase
    ) -> None:
        database.fail_read_at(1)
        database.fail_read_on("SELECT")
        database.revive()

        assert await database.fetch_one("SELECT body FROM notes") == {"body": "first"}
        assert database.injected == 0

    async def test_what_a_killed_process_left_can_still_be_read(
        self, database: FaultyDatabase
    ) -> None:
        """The tests of a killed run look at the database before they revive it."""

        database.kill_at(1)

        with pytest.raises(ProcessKilled):
            await database.execute("INSERT INTO notes (body) VALUES ('second')")

        assert await database.fetch_all("SELECT body FROM notes") == [{"body": "first"}]


class TestReturningWrites:
    """A statement with RETURNING gives rows as a read does, and it is a write."""

    async def test_it_is_counted_as_a_write(self, database: FaultyDatabase) -> None:
        rows = await database.execute_returning(
            "INSERT INTO notes (body) VALUES ('second') RETURNING id"
        )

        assert rows == [{"id": 2}]
        assert (database.reads, database.writes) == (0, 1)

    async def test_the_write_faults_reach_it(self, database: FaultyDatabase) -> None:
        database.fail_at(1)
        statement = "UPDATE notes SET body = 'changed' RETURNING id"

        with pytest.raises(InjectedFault, match="write 1 failed"):
            await database.execute_returning(statement)

        database.kill_on("UPDATE notes")

        with pytest.raises(ProcessKilled):
            await database.execute_returning(statement)

        assert await database.fetch_all("SELECT body FROM notes") == [{"body": "first"}]
