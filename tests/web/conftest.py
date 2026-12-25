from collections.abc import AsyncGenerator

import pytest

from app import settings
from app.adapters.database import ImplementsDatabase
from tests.web import watch
from tests.web.site import BASE_URL
from tests.web.site import Site
from tests.web.site import open_site
from tests.web.watch import Lines
from tests.web.watch import log


@pytest.fixture(autouse=True)
def own_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", BASE_URL)


@pytest.fixture
async def site(store: ImplementsDatabase, log: Lines) -> AsyncGenerator[Site]:
    async with open_site(store) as opened:
        yield opened

    assert watch.leaks(log.lines, opened.private) == []


__all__ = ["log"]
