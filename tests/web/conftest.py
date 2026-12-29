from collections.abc import AsyncGenerator

import pytest

from app import settings
from app.adapters.database import ImplementsDatabase
from app.adapters.postgres import PostgresDatabase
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
    """On PostgreSQL each side has the rights of its role and no others, so a statement
    that needs another right fails in the test of its page."""

    served, operated = (
        PostgresDatabase(f"{store._url}?role={role}")
        if isinstance(store, PostgresDatabase)
        else store
        for role in ("aid_api", "aid_operator")
    )

    async with open_site(store, served=served, operated=operated) as opened:
        yield opened

    if served is not store:
        await served.close()
        await operated.close()

    assert watch.leaks(log.lines, opened.private) == []


__all__ = ["log"]
