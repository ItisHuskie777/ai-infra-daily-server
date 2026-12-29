"""`deploy/postgres/roles.sh` as the administrator of a managed server runs it. Roles
belong to a whole server, so each test starts one of its own."""

import os
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import pytest

from app.adapters.postgres import PostgresDatabase
from scripts import local_postgres
from tests.fakes import stores
from tests.postgres import test_restore

pytestmark = [pytest.mark.postgres, pytest.mark.slow]

_SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "postgres" / "roles.sh"
_ROLES = (
    "migrator",
    "api",
    "app",
    "operator",
    "content",
    "maintain",
    "readonly",
    "departures",
)


@dataclass(frozen=True)
class _Server:
    url: str
    log: Path

    def address(self, role: str, password: str) -> str:
        return f"postgresql://{role}:{password}@127.0.0.1:{urlsplit(self.url).port}/aid"

    def run_script(self, user: str, password: str, *, suffix: str = "") -> str:
        """What it wrote to its standard error."""

        ended = subprocess.run(
            [_SCRIPT],
            env={
                "PATH": f"{local_postgres._programs()}:{os.environ['PATH']}",
                "PGHOST": "127.0.0.1",
                "PGPORT": str(urlsplit(self.url).port),
                "PGUSER": user,
                "PGPASSWORD": password,
                **{
                    f"AID_{role.upper()}_PASSWORD": f"canary-{role}{suffix}"
                    for role in _ROLES
                },
            },
            capture_output=True,
            text=True,
            check=False,
        )

        assert ended.returncode == 0, ended.stderr

        return ended.stderr


@pytest.fixture
def server(tmp_path: Path) -> Iterator[_Server]:
    # The log has every statement, as an administrator can have set it.
    changes = {
        "log_statement": "all",
        "logging_collector": "on",
        "log_directory": str(tmp_path),
        "log_filename": "server.log",
    }

    with local_postgres.running(changes=changes) as url:
        yield _Server(url, tmp_path / "server.log")


async def _can_log_in(address: str) -> bool:
    try:
        connection = await asyncpg.connect(address)
    except asyncpg.InvalidPasswordError:
        return False

    await connection.close()

    return True


@pytest.mark.parametrize("is_superuser", [True, False])
async def test_an_administrator_makes_everything_and_can_do_it_again(
    server: _Server, *, is_superuser: bool
) -> None:
    kind = "SUPERUSER" if is_superuser else "CREATEROLE CREATEDB"

    await stores.run(
        server.url, f"CREATE ROLE chief LOGIN {kind} PASSWORD 'chief-password'"
    )

    server.run_script("chief", "chief-password")
    migrator = PostgresDatabase(server.address("aid_migrator", "canary-migrator"))
    applied = await migrator.migrate(stores.MIGRATIONS / "postgres")
    await migrator.close()
    server.run_script("chief", "chief-password", suffix="-2")

    assert applied == ["0001_baseline.sql", "0002_grants.sql"]

    for role in _ROLES:
        name, password = f"aid_{role}", f"canary-{role}"
        assert await _can_log_in(server.address(name, f"{password}-2"))
        assert not await _can_log_in(server.address(name, password))

    assert "aid_migrator" in server.log.read_text()
    assert "canary-" not in server.log.read_text()


async def test_the_role_for_people_reads_and_no_more(server: _Server) -> None:
    server.run_script("postgres", str(urlsplit(server.url).password))
    address = server.address("aid_readonly", "canary-readonly")
    connection = await asyncpg.connect(address)

    with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
        await connection.execute("CREATE TEMPORARY TABLE mine (v TEXT)")

    assert await connection.fetchval("SHOW statement_timeout") == "30s"
    await connection.close()


async def _migrate(server: _Server) -> None:
    await stores.migrate(
        PostgresDatabase(server.address("aid_migrator", "canary-migrator"))
    )


async def test_the_role_for_the_export_reads_who_left_and_nothing_else(
    server: _Server,
) -> None:
    password = str(urlsplit(server.url).password)
    server.run_script("postgres", password)
    await _migrate(server)
    server.run_script("postgres", password)
    address = server.address("aid_departures", "canary-departures")
    connection = await asyncpg.connect(address)

    found = await connection.fetch(test_restore.export_query())

    assert [tuple(row)[1:] for row in found] == [("end", "", "0", "")]

    await connection.execute("SET default_transaction_read_only = off")

    for sql in (
        "SELECT email FROM users",
        "SELECT interests_json FROM users",
        "SELECT id FROM deliveries",
        "SELECT user_id FROM email_events",
        "SELECT actor FROM audit_log",
        "SELECT token_hash FROM sessions",
        "UPDATE users SET status = 'active'",
        "DELETE FROM users",
        "DELETE FROM suppressions",
        "CREATE TABLE mine (v TEXT)",
        "CREATE TEMPORARY TABLE mine (v TEXT)",
        "SELECT delete_drafts()",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await connection.execute(sql)

    await connection.close()
