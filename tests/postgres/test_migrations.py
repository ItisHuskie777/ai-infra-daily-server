import asyncio
import time
from pathlib import Path

import asyncpg
import pytest

from app.adapters import postgres
from app.adapters.database import DatabaseError
from app.adapters.postgres import PostgresDatabase
from tests.fakes import stores
from tests.instrumentation import logs

pytestmark = pytest.mark.postgres

_FILES = stores.MIGRATIONS / "postgres"


async def _applied(database: PostgresDatabase) -> list[object]:
    rows = await database.fetch_all("SELECT name FROM schema_migrations ORDER BY name")

    return [row["name"] for row in rows]


class TestTogether:
    async def test_processes_that_migrate_together_apply_each_file_once(
        self, empty_url: str
    ) -> None:
        processes = [PostgresDatabase(empty_url) for _ in range(6)]

        outcomes = await asyncio.gather(
            *(process.migrate(_FILES) for process in processes)
        )

        names = sorted(path.name for path in _FILES.glob("*.sql"))
        assert all(isinstance(outcome, list) for outcome in outcomes)
        assert sorted(name for outcome in outcomes for name in outcome) == names
        assert await _applied(processes[0]) == names

        for process in processes:
            await process.close()

    async def test_a_migration_waits_for_the_one_that_holds_the_lock(
        self, empty_url: str, tmp_path: Path
    ) -> None:
        slow = "CREATE TABLE once (v TEXT); SELECT pg_sleep(0.5);"
        (tmp_path / "0001_slow.sql").write_text(slow, encoding="utf-8")
        first, second = PostgresDatabase(empty_url), PostgresDatabase(empty_url)

        outcomes = await asyncio.gather(
            first.migrate(tmp_path), second.migrate(tmp_path)
        )

        assert sorted(outcomes, key=len) == [[], ["0001_slow.sql"]]
        await first.close()
        await second.close()

    async def test_a_migration_waits_longer_than_other_statements_may(
        self, empty_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        limits = {
            "lock_timeout": "50ms",
            "idle_in_transaction_session_timeout": "100ms",
        }

        monkeypatch.setattr(postgres, "_SESSION", postgres._SESSION | limits)
        slow = "CREATE TABLE once (v TEXT); SELECT pg_sleep(0.5);"
        (tmp_path / "0001_slow.sql").write_text(slow, encoding="utf-8")
        first, second = PostgresDatabase(empty_url), PostgresDatabase(empty_url)

        outcomes = await asyncio.gather(
            first.migrate(tmp_path), second.migrate(tmp_path)
        )

        assert sorted(outcomes, key=len) == [[], ["0001_slow.sql"]]
        # The limit is back for what comes after.
        shown = await first.fetch_one("SHOW lock_timeout")
        assert shown == {"lock_timeout": "50ms"}
        await first.close()
        await second.close()


class TestFailure:
    async def test_a_file_that_fails_leaves_nothing_and_ends_the_run(
        self, empty_url: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        files = {
            "0001_ok.sql": "CREATE TABLE kept (v TEXT);",
            "0002_bad.sql": "CREATE TABLE half (v TEXT); INSERT INTO no VALUES (1);",
            "0003_later.sql": "CREATE TABLE later (v TEXT);",
        }

        for name, script in files.items():
            (tmp_path / name).write_text(script, encoding="utf-8")

        database = PostgresDatabase(empty_url)

        outcome = await database.migrate(tmp_path)

        tables = await database.fetch_all(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"
        )

        assert outcome is DatabaseError.MIGRATION_FAILED
        assert [row["tablename"] for row in tables] == ["kept", "schema_migrations"]
        assert await _applied(database) == ["0001_ok.sql"]

        assert logs.interface_record(caplog, "PostgreSQL migration failed.") == {
            "migration": "0002_bad.sql"
        }

        await database.close()


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(postgres, "_TABLE_LOCK_TIMEOUT", "200ms")
    monkeypatch.setattr(postgres, "_TABLE_LOCK_PAUSES_SECONDS", (0.3,) * 20)


async def _with_table(url: str) -> PostgresDatabase:
    database = PostgresDatabase(url)
    await database.execute("CREATE TABLE busy (id INTEGER)")
    await database.execute("INSERT INTO busy VALUES (1)")

    return database


@pytest.mark.usefixtures("quick")
class TestBusyTable:
    async def test_readers_go_on_while_a_migration_waits_for_a_backup(
        self, empty_url: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        database = await _with_table(empty_url)
        script = "ALTER TABLE busy ADD COLUMN extra INTEGER NOT NULL DEFAULT 0;"
        (tmp_path / "0001_add.sql").write_text(script, encoding="utf-8")
        backup = await asyncpg.connect(empty_url)
        slowest = 0.0

        async with backup.transaction(isolation="repeatable_read", readonly=True):
            await backup.fetch("SELECT * FROM busy")

            migration = asyncio.create_task(
                PostgresDatabase(empty_url).migrate(tmp_path)
            )

            for _ in range(30):
                started = time.monotonic()
                await database.fetch_all("SELECT id FROM busy")
                slowest = max(slowest, time.monotonic() - started)
                # smell: the reads are spread over several attempts.
                await asyncio.sleep(0.05)

            was_waiting = not migration.done()

        assert await migration == ["0001_add.sql"]
        assert was_waiting
        assert slowest < 1

        assert logs.interface_records(
            caplog, "A migration waits for a table that is in use; trying again."
        )[0] == {"migration": "0001_add.sql", "delay_seconds": 0.3}

        await backup.close()
        await database.close()

    async def test_a_table_that_stays_in_use_ends_the_migration(
        self,
        empty_url: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(postgres, "_TABLE_LOCK_PAUSES_SECONDS", (0.0, 0.0))
        database = await _with_table(empty_url)
        script = "CREATE TABLE half (v TEXT);\nDROP TABLE busy;"
        (tmp_path / "0001_drop.sql").write_text(script, encoding="utf-8")

        async with database.atomic():
            await database.fetch_all("SELECT id FROM busy")
            other = PostgresDatabase(empty_url)
            outcome = await other.migrate(tmp_path)

        assert outcome is DatabaseError.MIGRATION_FAILED
        assert await _applied(database) == []
        found = await database.fetch_one("SELECT to_regclass('half') IS NULL AS gone")
        assert found == {"gone": True}

        assert logs.interface_record(
            caplog, "A migration gave up: a table it needs stayed in use."
        ) == {"migration": "0001_drop.sql"}

        await other.close()
        await database.close()


_CONCURRENT = """-- aid: outside a transaction
-- Built beside the writers; a broken one is removed first.
DROP INDEX CONCURRENTLY IF EXISTS busy_id;
CREATE INDEX CONCURRENTLY busy_id ON busy (id);
"""


class TestOutsideATransaction:
    async def test_processes_together_build_an_index_beside_the_writers(
        self, empty_url: str, tmp_path: Path
    ) -> None:
        database = await _with_table(empty_url)
        (tmp_path / "0001_index.sql").write_text(_CONCURRENT, encoding="utf-8")
        processes = [PostgresDatabase(empty_url) for _ in range(4)]

        async with asyncio.timeout(30):
            outcomes = await asyncio.gather(
                *(process.migrate(tmp_path) for process in processes)
            )

        assert sorted(outcomes, key=len) == [[], [], [], ["0001_index.sql"]]

        assert await database.fetch_all(
            "SELECT indisvalid FROM pg_index WHERE indexrelid = 'busy_id'::regclass"
        ) == [{"indisvalid": True}]

        for process in (*processes, database):
            await process.close()

    async def test_a_file_that_failed_half_way_is_run_again_from_its_start(
        self, empty_url: str, tmp_path: Path
    ) -> None:
        """Two equal values make the build fail and leave a broken index behind."""

        database = await _with_table(empty_url)
        await database.execute("INSERT INTO busy VALUES (1)")
        script = _CONCURRENT.replace("CREATE INDEX", "CREATE UNIQUE INDEX")
        (tmp_path / "0001_index.sql").write_text(script, encoding="utf-8")

        first = await database.migrate(tmp_path)
        await database.execute("DELETE FROM busy")
        second = await database.migrate(tmp_path)

        assert first is DatabaseError.MIGRATION_FAILED
        assert second == ["0001_index.sql"]
        await database.close()
