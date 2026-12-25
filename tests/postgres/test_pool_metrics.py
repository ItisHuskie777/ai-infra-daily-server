"""The pool metrics are what the pool is when the scraper asks, in every process that
opens its database through the commands."""

import asyncio

import pytest

from app import settings
from app.commands import _common
from tests.fakes.delivery import counted

pytestmark = pytest.mark.postgres


def _shown() -> tuple[float, float]:
    return counted("aid_db_pool_in_use"), counted("aid_db_pool_size")


async def test_the_metrics_follow_the_pool_under_load(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DATABASE_URL", postgres_url)
    monkeypatch.setattr(settings, "DATABASE_POOL_MIN", 1)
    monkeypatch.setattr(settings, "DATABASE_POOL_MAX", 4)
    database = _common.open_database()
    unopened = _shown()
    inside = asyncio.Barrier(4)
    seen = asyncio.Event()

    async def hold() -> None:
        async with database.atomic():
            await inside.wait()
            await seen.wait()

    async with asyncio.TaskGroup() as tasks:
        for _ in range(3):
            tasks.create_task(hold())

        await inside.wait()
        # From a thread, as the worker's port reads them.
        held = await asyncio.to_thread(_shown)
        seen.set()

    idle = _shown()
    await database.close()

    assert unopened == (0, 0)
    assert held == (3, 3)
    assert idle == (0, 3)
    assert _shown() == (0, 0)
