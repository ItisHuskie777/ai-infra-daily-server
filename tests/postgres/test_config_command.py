"""`aid config check --database`, a step of a release before the new version starts."""

import argparse

import pytest

from app import settings
from app.adapters.postgres import PostgresDatabase
from app.commands import config
from tests.fakes import stores

pytestmark = pytest.mark.postgres


def _arguments(*commands: str) -> argparse.Namespace:
    return argparse.Namespace(checked=[*commands], database=True, allow_examples=True)


@pytest.fixture
async def url(empty_url: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(settings, "DATABASE_URL", empty_url)

    return empty_url


async def test_before_the_migration_only_the_migration_is_ready(
    url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await config.run(_arguments("migrate")) == 0
    assert await config.run(_arguments("maintain")) == 3

    assert url != ""
    assert "cannot be asked" in capsys.readouterr().out


async def test_a_worker_wants_a_synchronous_standby_or_a_word_that_there_is_none(
    url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    await stores.migrate(PostgresDatabase(url))

    assert await config.run(_arguments("deliver")) == 3
    assert "no standby is synchronous" in capsys.readouterr().out
    assert await config.run(_arguments("maintain")) == 0

    monkeypatch.setattr(settings, "DATABASE_REPLICATION", "none")

    assert await config.run(_arguments("deliver")) == 0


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
    url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    await stores.migrate(PostgresDatabase(url))
    monkeypatch.setattr(settings, "DATABASE_URL", f"{url}?role=aid_content")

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
