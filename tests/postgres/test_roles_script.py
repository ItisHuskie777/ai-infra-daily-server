"""`deploy/postgres/roles.sh` as the administrator of a managed server runs it. Roles
belong to a whole server, so each test starts one of its own."""

import argparse
import os
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import pytest

from app import settings
from app.adapters.postgres import PostgresDatabase
from app.commands import config
from scripts import local_postgres
from tests.fakes import stores
from tests.postgres import test_restore

pytestmark = [pytest.mark.postgres, pytest.mark.slow]

_SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "postgres" / "roles.sh"
_PAGES = _SCRIPT.parents[2] / "docs" / "operations"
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

    # As at the end of a change of passwords.
    for role in _ROLES:
        await stores.run(server.url, f"ALTER ROLE aid_{role} NOLOGIN")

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


def _second_login(role: str) -> list[str]:
    """What the page says for `aid_api`, for another role."""

    page = (_PAGES / "runbooks" / "secret-rotation.md").read_text()
    block = next(b for b in re.findall(r"```sql\n(.*?)```", page, re.S) if "_2" in b)

    return [
        statement.strip()
        for statement in block.replace("aid_api", role).split(";")
        if statement.strip() != ""
    ]


async def _rights(address: str) -> list[tuple[object, ...]]:
    """On every column, table and function, as the server tells this login."""

    connection = await asyncpg.connect(address)

    try:
        rows = await connection.fetch(
            "SELECT c.relname || '.' || a.attname, r.kind, "
            "has_column_privilege(c.oid, a.attnum, r.kind) "
            "FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND attnum > 0 "
            "CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE']) AS r (kind) "
            "WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' "
            "UNION ALL SELECT c.relname, 'DELETE', "
            "has_table_privilege(c.oid, 'DELETE') "
            "FROM pg_class c "
            "WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' "
            "UNION ALL SELECT p.oid::regprocedure::text, 'EXECUTE', "
            "has_function_privilege(p.oid, 'EXECUTE') FROM pg_proc p "
            "WHERE p.pronamespace = 'public'::regnamespace ORDER BY 1, 2"
        )
    finally:
        await connection.close()

    return [tuple(row) for row in rows]


@pytest.fixture
async def installed(server: _Server) -> _Server:
    """By an administrator without the rights of a superuser."""

    await stores.run(
        server.url, "CREATE ROLE chief LOGIN CREATEROLE CREATEDB PASSWORD 'chief'"
    )

    server.run_script("chief", "chief")
    await _migrate(server)

    return server


async def _add_login(server: _Server, role: str, *, takes_its_place: bool) -> str:
    make, take_place = _second_login(role)
    chief = server.address("chief", "chief").replace("/aid", "/postgres")
    await stores.run(chief, make)
    await stores.run(chief, f"ALTER ROLE {role}_2 PASSWORD 'second'")

    if takes_its_place:
        await stores.run(chief, take_place)

    return server.address(f"{role}_2", "second")


async def _says(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    address: str,
) -> str:
    monkeypatch.setattr(settings, "DATABASE_URL", address)
    monkeypatch.setattr(settings, "DATABASE_REPLICATION", "none")

    await config.run(
        argparse.Namespace(
            checked=[command], database=True, allow_examples=True, connections=None
        )
    )

    return capsys.readouterr().out.partition("database: ")[2]


_LOGINS = {
    "aid_api": "serve",
    "aid_app": "deliver",
    "aid_content": "content",
    "aid_maintain": "maintain",
    "aid_operator": "admin",
    "aid_migrator": "migrate",
}


async def test_a_second_login_has_the_rights_of_the_first_and_is_accepted(
    installed: _Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for role, command in _LOGINS.items():
        first = installed.address(role, f"canary-{role.removeprefix('aid_')}")
        second = await _add_login(installed, role, takes_its_place=True)

        assert await _rights(second) == await _rights(first)
        assert await _says(capsys, monkeypatch, command, first) == "ok\n"
        assert await _says(capsys, monkeypatch, command, second) == "ok\n"

    # What a pool does between two users of a connection does not undo it.
    connection = await asyncpg.connect(second)
    await connection.reset()
    assert await connection.fetchval("SELECT current_user") == "aid_migrator"
    await connection.close()


async def test_a_plain_member_is_accepted_but_not_for_the_migration(
    installed: _Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    api = await _add_login(installed, "aid_api", takes_its_place=False)
    first = installed.address("aid_api", "canary-api")
    migrator = await _add_login(installed, "aid_migrator", takes_its_place=False)

    assert await _rights(api) == await _rights(first)
    assert await _says(capsys, monkeypatch, "serve", api) == "ok\n"

    assert "this command runs as aid_app" in await _says(
        capsys, monkeypatch, "deliver", api
    )

    said = await _says(capsys, monkeypatch, "migrate", migrator)
    assert "would own the tables it makes" in said


@pytest.mark.parametrize("takes_its_place", [True, False])
async def test_a_login_with_a_role_too_many_is_refused(
    installed: _Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    takes_its_place: bool,
) -> None:
    address = await _add_login(installed, "aid_api", takes_its_place=takes_its_place)
    assert await _says(capsys, monkeypatch, "serve", address) == "ok\n"

    await stores.run(installed.url, "GRANT aid_departures TO aid_api_2")

    assert "also a member of aid_departures" in await _says(
        capsys, monkeypatch, "serve", address
    )

    await stores.run(installed.url, "ALTER ROLE aid_api_2 SUPERUSER")
    assert "as a superuser" in await _says(capsys, monkeypatch, "serve", address)


async def test_a_member_is_not_read_only_until_it_is_told(installed: _Server) -> None:
    """As the page warns: what was set for a role is not handed on."""

    address = await _add_login(installed, "aid_readonly", takes_its_place=True)

    async def settings_of_a_session() -> tuple[str, str]:
        connection = await asyncpg.connect(address)

        try:
            return (
                await connection.fetchval("SHOW default_transaction_read_only"),
                await connection.fetchval("SHOW statement_timeout"),
            )
        finally:
            await connection.close()

    assert await settings_of_a_session() == ("off", "0")

    page = (_PAGES / "runbooks" / "secret-rotation.md").read_text()

    for setting in re.findall(r"`ALTER ROLE \.\.\. (SET [^`]+)`", page):
        await stores.run(installed.url, f"ALTER ROLE aid_readonly_2 {setting}")

    assert await settings_of_a_session() == ("on", "30s")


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
    assert await connection.fetchval("SHOW default_transaction_read_only") == "on"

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
