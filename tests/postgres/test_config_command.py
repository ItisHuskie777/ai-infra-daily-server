"""`aid config check --database`, a step of a release before the new version starts."""

import argparse
from collections.abc import Awaitable
from collections.abc import Callable
from urllib.parse import urlsplit

import asyncpg
import pytest

from app import settings
from app.adapters.postgres import PostgresDatabase
from app.commands import config
from tests.fakes import stores

pytestmark = pytest.mark.postgres


def _arguments(*commands: str, connections: int | None = None) -> argparse.Namespace:
    return argparse.Namespace(
        checked=[*commands],
        database=True,
        allow_examples=True,
        connections=connections,
    )


@pytest.fixture
async def url(empty_url: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(settings, "DATABASE_URL", empty_url)

    return empty_url


@pytest.fixture
def sign_in(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], Awaitable[None]]:
    async def change(role: str) -> None:
        database = urlsplit(url).path.removeprefix("/")
        address = await stores.login_as(url, database, role)
        monkeypatch.setattr(settings, "DATABASE_URL", address)

    return change


async def test_before_the_migration_only_the_migration_is_ready(
    url: str,
    sign_in: Callable[[str], Awaitable[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert await config.run(_arguments("maintain")) == 3
    assert "cannot be asked" in capsys.readouterr().out

    # The script that makes the roles runs before; the migration makes only the others.
    await stores.run(
        url,
        "DO $$ BEGIN CREATE ROLE aid_migrator; "
        "EXCEPTION WHEN duplicate_object THEN NULL; END $$",
    )

    await sign_in("aid_migrator")
    assert await config.run(_arguments("migrate")) == 0


async def test_a_worker_wants_a_synchronous_standby_or_a_word_that_there_is_none(
    url: str,
    sign_in: Callable[[str], Awaitable[None]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await stores.migrate(PostgresDatabase(url))
    await sign_in("aid_app")

    assert await config.run(_arguments("deliver")) == 3
    assert "no standby is synchronous" in capsys.readouterr().out

    monkeypatch.setattr(settings, "DATABASE_REPLICATION", "none")

    assert await config.run(_arguments("deliver")) == 0


async def test_the_role_of_another_command_is_reported(
    url: str,
    sign_in: Callable[[str], Awaitable[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    await stores.migrate(PostgresDatabase(url))

    for role, is_ready in (("aid_maintain", True), ("aid_operator", False)):
        await sign_in(role)
        assert (await config.run(_arguments("maintain")) == 0) is is_ready

    assert (
        "the address signs in as aid_operator, and this command runs as aid_maintain"
        in capsys.readouterr().out
    )

    assert await config.run(_arguments("admin", "import-legacy")) == 0


async def test_a_schema_of_another_release_is_reported(
    url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    await stores.migrate(PostgresDatabase(url))

    await stores.run(
        url, "INSERT INTO schema_migrations VALUES ('0100_later.sql', now())"
    )

    assert await config.run(_arguments("maintain")) == 3
    assert "the schema has version 100" in capsys.readouterr().out


async def test_a_hold_below_the_least_of_the_database_is_reported(
    url: str,
    sign_in: Callable[[str], Awaitable[None]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await stores.migrate(PostgresDatabase(url))
    await sign_in("aid_content")

    async def database_is_ready() -> bool:
        await config.run(_arguments("content"))

        return "database: ok" in capsys.readouterr().out

    # The least is 600 seconds at first, and the setting 30 minutes.
    assert await database_is_ready()

    for minutes, is_ready in ((9, False), (10, True), (60, True)):
        monkeypatch.setattr(settings, "CANARY_HOLD_MINUTES", minutes)
        assert await database_is_ready() == is_ready

    await stores.run(url, "UPDATE edition_rules SET min_hold_seconds = 3601")
    assert not await database_is_ready()


async def test_a_superuser_is_refused_also_in_the_place_of_a_role(
    url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    await stores.migrate(PostgresDatabase(url))

    for address in (url, f"{url}?role=aid_maintain"):
        monkeypatch.setattr(settings, "DATABASE_URL", address)

        assert await config.run(_arguments("maintain")) == 3
        assert "signs in as a superuser" in capsys.readouterr().out


async def test_too_few_connections_are_a_warning_with_both_numbers(
    url: str,
    sign_in: Callable[[str], Awaitable[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    await stores.migrate(PostgresDatabase(url))
    connection = await asyncpg.connect(url)

    try:
        allowed = await connection.fetchval(
            "SELECT sum(CASE name WHEN 'max_connections' THEN 1 ELSE -1 END "
            "* setting::int)::int FROM pg_settings WHERE name IN "
            "('max_connections', 'superuser_reserved_connections', "
            "'reserved_connections')"
        )
    finally:
        await connection.close()

    await sign_in("aid_maintain")

    assert await config.run(_arguments("maintain", connections=allowed)) == 0
    assert "warning" not in capsys.readouterr().out

    assert await config.run(_arguments("maintain", connections=allowed + 1)) == 0
    said = capsys.readouterr().out
    assert "database: ok" in said
    assert f"open {allowed} connections" in said
    assert f"opens {allowed + 1} at most" in said
