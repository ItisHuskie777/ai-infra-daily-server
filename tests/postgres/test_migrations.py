import asyncio
from pathlib import Path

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
