import os
from collections.abc import AsyncGenerator

import pytest
from hypothesis import HealthCheck
from hypothesis import settings
from hypothesis.database import DirectoryBasedExampleDatabase

from app.adapters.database import SqliteDatabase
from tests.fakes.world import World
from tests.fakes.world import build_world
from tests.instrumentation import recorder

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
settings.register_profile(
    "nightly", max_examples=2000, stateful_step_count=50, **_EXPLORING, **_SHARED
)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "fast"))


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
    """The service over fakes with three enabled sources: alpha, beta and gamma."""
    built = await build_world()

    yield built

    await built.close()


def pytest_sessionfinish() -> None:
    recorder.write_if_requested()
