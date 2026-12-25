import asyncio
import os
from collections.abc import AsyncGenerator
from collections.abc import Generator
from collections.abc import Iterator
from pathlib import Path

import pytest
from hypothesis import HealthCheck
from hypothesis import settings
from hypothesis.database import DirectoryBasedExampleDatabase

from app.adapters.database import ImplementsDatabase
from app.adapters.database import SqliteDatabase
from app.adapters.postgres import PostgresDatabase
from tests.fakes import stores
from tests.fakes.stores import OpenDatabase
from tests.fakes.world import World
from tests.fakes.world import build_world

# A mutation tool such as mutmut runs each test several times in one process, on a new
# instance of its test class each time, which Hypothesis reports as a health problem.
# The tests keep no state on the instance, so the report is switched off.
_SHARED = {
    "deadline": None,
    "suppress_health_check": [HealthCheck.differing_executors],
}
# Pull requests replay the same cases on every run; the weekly run explores new ones.
# NOTE: `derandomize` and `database` are stated for every profile. When a `CI`
# environment variable exists, Hypothesis makes a derandomised profile without a
# database its default, and a profile registered here inherits whatever it does not
# set. The first two exploring runs on GitHub were derandomised for that reason.
_EXPLORING = {
    "derandomize": False,
    "database": DirectoryBasedExampleDatabase(".hypothesis/examples"),
}
settings.register_profile(
    "fast", max_examples=50, derandomize=True, database=None, **_SHARED
)
settings.register_profile("ci", max_examples=200, **_EXPLORING, **_SHARED)
settings.register_profile("nightly", max_examples=2000, **_EXPLORING, **_SHARED)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "fast"))


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """A test that needs the server says so, or `-m "not postgres"` would run it."""

    unmarked = [
        item.nodeid
        for item in items
        if "postgres_server" in getattr(item, "fixturenames", ())
        and item.get_closest_marker("postgres") is None
    ]

    if unmarked:
        raise pytest.UsageError(f"not marked `postgres`: {', '.join(unmarked)}")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """PostgreSQL is the engine of the service, so on CI a skipped test of it is a
    failure and not a letter in the output."""

    report = yield

    if (
        report.skipped
        and "CI" in os.environ
        and item.get_closest_marker("postgres") is not None
    ):
        report.outcome = "failed"
        report.longrepr = "A PostgreSQL test was skipped on CI."

    return report


_OPENED: list[SqliteDatabase] = []
_connect = SqliteDatabase.connect


async def _recording_connect(database: SqliteDatabase) -> None:
    await _connect(database)

    if not any(opened is database for opened in _OPENED):
        _OPENED.append(database)


@pytest.fixture(autouse=True)
async def close_databases_left_open(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[None]:
    """An open SQLite connection keeps a thread alive. A test that fails before it
    closes its database would leave pytest waiting for that thread after the report,
    and a CI job would run into its time limit where it should fail at once. Every
    database a test opens is recorded here and closed after the test."""

    monkeypatch.setattr(SqliteDatabase, "connect", _recording_connect)

    yield

    while _OPENED:
        await _OPENED.pop().close()


@pytest.fixture
async def world() -> AsyncGenerator[World]:
    """The stages of a content run over fakes with three enabled sources:
    alpha, beta and gamma."""

    built = await build_world()

    yield built

    await built.close()


@pytest.fixture(scope="session")
def postgres_server() -> Iterator[str]:
    with stores.server() as address:
        yield address


@pytest.fixture(scope="session")
def postgres_template(postgres_server: str) -> Iterator[str]:
    """The name of a database with the schema and no rows."""

    name = stores.new_name()

    asyncio.run(
        stores.create(
            postgres_server,
            name,
            options="TEMPLATE template0 LC_COLLATE 'C' LC_CTYPE 'C' ENCODING 'UTF8'",
        )
    )

    address = stores.address_of(postgres_server, name)
    asyncio.run(_migrate_postgres(address))

    yield name

    asyncio.run(stores.drop(postgres_server, name))


async def _migrate_postgres(address: str) -> None:
    await stores.migrate(PostgresDatabase(address))


@pytest.fixture
def postgres_url(postgres_server: str, postgres_template: str) -> Iterator[str]:
    """The address of a database of its own for the test, with the schema."""

    name = stores.new_name()

    asyncio.run(
        stores.create(postgres_server, name, options=f"TEMPLATE {postgres_template}")
    )

    yield stores.address_of(postgres_server, name)

    asyncio.run(stores.drop(postgres_server, name))


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def open_store(request: pytest.FixtureRequest, tmp_path: Path) -> OpenDatabase:
    """Opens the test's database, with the schema, once for every call: each result
    has connections of its own, as each process of the service has."""

    if request.param == "postgres":
        address = request.getfixturevalue("postgres_url")

        return lambda: PostgresDatabase(address)

    path = str(tmp_path / "store.sqlite")
    asyncio.run(stores.migrate(SqliteDatabase(path)))

    return lambda: SqliteDatabase(path)


@pytest.fixture
async def store(open_store: OpenDatabase) -> AsyncGenerator[ImplementsDatabase]:
    database = open_store()

    yield database

    await database.close()
