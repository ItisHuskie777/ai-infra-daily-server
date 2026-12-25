from collections.abc import AsyncGenerator

import pytest

from app.maintenance import context
from app.maintenance.context import MaintenanceContext
from tests.fakes.stores import OpenDatabase


@pytest.fixture
async def ctx(open_store: OpenDatabase) -> AsyncGenerator[MaintenanceContext]:
    opened = context.default(open_store)

    yield opened

    await opened.close()
