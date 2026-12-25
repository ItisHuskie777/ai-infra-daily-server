from collections.abc import AsyncGenerator

import pytest

from app.adapters.postgres import PostgresDatabase
from tests.fakes import stores


@pytest.fixture
async def database(postgres_url: str) -> AsyncGenerator[PostgresDatabase]:
    opened = PostgresDatabase(postgres_url)

    yield opened

    await opened.close()


@pytest.fixture
async def rivals(postgres_url: str) -> AsyncGenerator[list[PostgresDatabase]]:
    """Eight processes, as far as the server can tell: each has its own connection,
    and all are open, so that a race starts even."""

    opened = [PostgresDatabase(postgres_url, pool_max=2) for _ in range(8)]

    for rival in opened:
        await rival.connect()

    yield opened

    for rival in opened:
        await rival.close()


@pytest.fixture
async def empty_url(postgres_server: str) -> AsyncGenerator[str]:
    name = stores.new_name()
    await stores.create(postgres_server, name, options="TEMPLATE template0")

    yield stores.address_of(postgres_server, name)

    await stores.drop(postgres_server, name)
