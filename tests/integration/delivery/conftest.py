import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest

from app import settings
from app.adapters.database import SqliteDatabase
from tests.fakes import delivery
from tests.fakes import stores
from tests.fakes.delivery import DeliveryWorld


@pytest.fixture(autouse=True)
def quick_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rate that no test waits for, and no canaries by chance."""

    monkeypatch.setattr(settings, "EMAIL_SENDS_PER_SECOND", 10_000.0)
    monkeypatch.setattr(settings, "EMAIL_REQUESTS_PER_SECOND", 10_000.0)
    monkeypatch.setattr(settings, "DELIVERY_WORKERS", 1)
    monkeypatch.setattr(settings, "CANARY_PERCENT", 0.0)


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def world_address(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    if request.param == "postgres":
        return str(request.getfixturevalue("postgres_url"))

    path = str(tmp_path / "delivery.sqlite")
    asyncio.run(stores.migrate(SqliteDatabase(path)))

    return path


@pytest.fixture
async def world(world_address: str) -> AsyncGenerator[DeliveryWorld]:
    """At eight in the morning in London, on each engine."""

    if world_address.startswith("postgresql://"):
        built = await delivery.create_world(delivery.postgres(world_address))
        built.served = delivery.postgres(f"{world_address}?role=aid_app")()
    else:
        built = await delivery.create_world(None, path=world_address)

    yield built

    await built.close()
    await built.served.close()
    await built.database.close()
