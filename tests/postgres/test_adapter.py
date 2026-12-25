"""What only PostgreSQL does: blocks that do not wait for each other, rows that are
skipped because someone holds them, deadlocks, and connections that break."""

import asyncio
from pathlib import Path

import asyncpg
import pytest

from app.adapters import postgres
from app.adapters.database import DatabaseError
from app.adapters.database import ImplementsDatabase
from app.adapters.postgres import PostgresDatabase
from tests.instrumentation import logs

pytestmark = pytest.mark.postgres

_CLAIM = postgres.POSTGRES.claim(
    table="llm_usage",
    key="day",
    where="tokens = 0",
    order_by="day",
    assignments="tokens = ?",
    returning="day",
)

_END_THE_OTHERS = (
    "SELECT pg_terminate_backend(pid, {patience}) FROM pg_stat_activity "
    "WHERE datname = current_database() AND pid <> pg_backend_pid() "
    "AND backend_type = 'client backend'"
)


async def _add_days(database: ImplementsDatabase, count: int) -> None:
    await database.execute_many(
        "INSERT INTO llm_usage (day) VALUES (?)",
        [(f"{number:04d}",) for number in range(count)],
    )


async def _add_tokens(database: ImplementsDatabase, day: str) -> None:
    await database.execute(
        "UPDATE llm_usage SET tokens = tokens + 1 WHERE day = ?", (day,)
    )


async def _tokens(database: ImplementsDatabase) -> dict[object, object]:
    rows = await database.fetch_all("SELECT day, tokens FROM llm_usage")

    return {row["day"]: row["tokens"] for row in rows}


class TestAtomic:
    async def test_other_tasks_neither_wait_for_a_block_nor_see_into_it(
        self, database: PostgresDatabase
    ) -> None:
        await _add_days(database, 2)

        async def other() -> dict[object, object]:
            await _add_tokens(database, "0001")

            return await _tokens(database)

        async with database.atomic():
            await _add_tokens(database, "0000")
            seen_by_other = await asyncio.wait_for(asyncio.create_task(other()), 10)
            seen_inside = await _tokens(database)

        assert seen_by_other == {"0000": 0, "0001": 1}
        assert seen_inside == {"0000": 1, "0001": 1}
        assert await _tokens(database) == {"0000": 1, "0001": 1}

    async def test_a_block_inside_a_block_does_not_let_writes_out_of_the_outer_one(
        self, database: PostgresDatabase
    ) -> None:
        await _add_days(database, 1)

        with pytest.raises(asyncpg.UniqueViolationError):
            async with database.atomic():
                async with database.atomic():
                    await _add_tokens(database, "0000")

                await _add_tokens(database, "0000")
                await _add_days(database, 1)

        assert await _tokens(database) == {"0000": 0}

    async def test_a_cancelled_block_changes_nothing_and_frees_its_connection(
        self, postgres_url: str
    ) -> None:
        database = PostgresDatabase(postgres_url, pool_max=1)
        await _add_days(database, 1)
        inside = asyncio.Event()

        async def write_and_wait() -> None:
            async with database.atomic():
                await _add_tokens(database, "0000")
                inside.set()
                await database.fetch_one("SELECT pg_sleep(60)")

        task = asyncio.create_task(write_and_wait())
        await inside.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert await _tokens(database) == {"0000": 0}
        await database.close()


class TestClaim:
    async def test_workers_that_claim_together_never_take_the_same_row(
        self, database: PostgresDatabase, rivals: list[PostgresDatabase]
    ) -> None:
        await _add_days(database, 200)

        async def work(rival: PostgresDatabase) -> list[object]:
            taken: list[object] = []

            while rows := await rival.execute_returning(_CLAIM, (7, 1)):
                taken.extend(row["day"] for row in rows)

            return taken

        taken = await asyncio.gather(*(work(rival) for rival in rivals))

        days = [day for each in taken for day in each]
        assert len(days) == 200
        assert len(set(days)) == 200

    async def test_a_row_that_someone_holds_is_passed_over(
        self, database: PostgresDatabase, rivals: list[PostgresDatabase]
    ) -> None:
        await _add_days(database, 2)

        async with database.atomic():
            await database.execute_returning(_CLAIM, (1, 5))

            other = await asyncio.wait_for(
                rivals[0].execute_returning(_CLAIM, (10, 6)), 10
            )

        assert other == [{"day": "0001"}]
        assert await _tokens(database) == {"0000": 5, "0001": 6}


class TestFailures:
    async def test_a_statement_that_lost_a_deadlock_is_sent_again(
        self, database: PostgresDatabase, rivals: list[PostgresDatabase]
    ) -> None:
        """Two transactions take two rows in opposite order; the server ends one."""

        await _add_days(database, 2)
        first = ("UPDATE llm_usage SET tokens = tokens + 1 WHERE day = '0000'", ())
        pause = ("SELECT pg_sleep(0.3)", ())
        second = ("UPDATE llm_usage SET tokens = tokens + 1 WHERE day = '0001'", ())

        await asyncio.gather(
            rivals[0].transaction([first, pause, second]),
            rivals[1].transaction([second, pause, first]),
        )

        assert await _tokens(database) == {"0000": 2, "0001": 2}

    async def test_a_read_survives_the_loss_of_its_connection(
        self, database: PostgresDatabase, rivals: list[PostgresDatabase]
    ) -> None:
        """The server is not waited for, so the read meets the connection at every
        stage of its end; one round would meet one stage."""

        await _add_days(database, 1)

        for _ in range(50):
            await rivals[0].fetch_all(_END_THE_OTHERS.format(patience=0))
            assert await _tokens(database) == {"0000": 0}

    async def test_a_write_after_the_loss_of_its_connection_gets_a_new_one(
        self, database: PostgresDatabase, rivals: list[PostgresDatabase]
    ) -> None:
        await _add_days(database, 1)
        await rivals[0].fetch_all(_END_THE_OTHERS.format(patience=5000))
        await _tokens(database)

        await _add_tokens(database, "0000")

        assert await _tokens(database) == {"0000": 1}

    async def test_a_write_cut_off_half_way_is_reported_and_not_repeated(
        self, database: PostgresDatabase, rivals: list[PostgresDatabase]
    ) -> None:
        await _add_days(database, 1)

        slow = asyncio.create_task(
            database.execute(
                "UPDATE llm_usage SET tokens = tokens + 1 FROM pg_sleep(30)"
            )
        )

        while not await rivals[0].fetch_all(  # noqa: ASYNC110  # The server has no event.
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = current_database() AND wait_event = 'PgSleep'"
        ):
            await asyncio.sleep(0.01)  # smell: waits for the server to start the write

        with pytest.raises((asyncpg.PostgresError, OSError)):
            await slow

        assert await _tokens(database) == {"0000": 0}

    async def test_every_connection_has_limits_that_outlive_its_return(
        self, database: PostgresDatabase
    ) -> None:
        async with database.atomic():
            pass

        row = await database.fetch_one(
            "SELECT current_setting('idle_in_transaction_session_timeout') AS idle, "
            "current_setting('lock_timeout') AS lock, "
            "current_setting('tcp_keepalives_idle') AS alive"
        )

        assert row == {"idle": "30s", "lock": "10s", "alive": "30"}

    async def test_a_block_that_the_server_ended_leaves_the_pool_usable(
        self, postgres_url: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        limit = {"idle_in_transaction_session_timeout": "50ms"}
        monkeypatch.setattr(postgres, "_SESSION", postgres._SESSION | limit)
        database = PostgresDatabase(postgres_url, pool_max=1)
        await _add_days(database, 1)

        for _ in range(3):
            with pytest.raises((asyncpg.PostgresError, asyncpg.InterfaceError)):
                async with database.atomic():
                    await _add_tokens(database, "0000")
                    # smell: the server ends what is idle for longer than its limit
                    await asyncio.sleep(0.5)
                    await _add_tokens(database, "0000")

        await _add_tokens(database, "0000")

        assert await _tokens(database) == {"0000": 1}
        await database.close()

    async def test_a_server_that_does_not_answer_is_tried_until_the_patience_ends(
        self, unused_tcp_port: int, caplog: pytest.LogCaptureFixture
    ) -> None:
        database = PostgresDatabase(
            f"postgresql://postgres@127.0.0.1:{unused_tcp_port}/none",
            reconnect_patience_seconds=0.5,
        )

        with pytest.raises(OSError, match="onnect"):
            await database.connect()

        waits = logs.interface_records(
            caplog, "The database cannot be reached; trying again."
        )

        assert waits == [{"delay_seconds": 0.1}, {"delay_seconds": 0.2}]
        await database.close()

    async def test_closing_cuts_off_a_statement_that_does_not_end(
        self,
        postgres_url: str,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(postgres, "_CLOSE_PATIENCE_SECONDS", 0.2)
        database = PostgresDatabase(postgres_url)
        started = asyncio.Event()

        async def hold() -> None:
            async with database.atomic():
                started.set()
                await database.execute("SELECT pg_sleep(60)")

        task = asyncio.create_task(hold())
        await started.wait()
        await database.close()

        with pytest.raises((asyncpg.PostgresError, asyncpg.InterfaceError, OSError)):
            await task

        assert (
            logs.interface_record(
                caplog, "Database connections were still in use at closing."
            )
            == {}
        )

    async def test_a_backup_is_left_to_the_tools_of_the_server(
        self, database: PostgresDatabase, tmp_path: Path
    ) -> None:
        outcome = await database.backup(tmp_path / "copy")

        assert outcome is DatabaseError.NOT_SUPPORTED
