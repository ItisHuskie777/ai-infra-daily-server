import asyncio
from collections.abc import AsyncGenerator
from typing import override

import httpx
import pytest

from app.context import AbstractContext
from app.context import ImplementsSourceAdapter
from app.models import Source
from app.models import SourceItem
from app.models import SourceKind
from app.result import OnSuccess
from tests.fakes.api import api_client
from tests.fakes.world import World
from tests.instrumentation.secret_watch import no_secret_leaves

TABLES = (
    "sources",
    "threads",
    "events",
    "digests",
    "digest_events",
    "feedback",
    "preferences",
    "quiz_answers",
    "runs",
    "run_lease",
)


async def dump(world: World) -> dict[str, list[dict[str, object]]]:
    """Every row of the tables an API request may change, without item vectors."""

    return {
        table: [
            dict(row)
            for row in await world.database.fetch_all(
                f"SELECT * FROM {table} ORDER BY 1, 2"
            )
        ]
        for table in TABLES
    }


class GatedAdapter(ImplementsSourceAdapter):
    """Takes the place of the world's adapter in the world's own context. A fetch
    returns nothing; while `hold` is set it first waits for `release`, which keeps a
    run in progress for as long as a test needs."""

    def __init__(self) -> None:
        self.hold = False
        self.release = asyncio.Event()
        self.started = asyncio.Event()

    @property
    @override
    def kind(self) -> SourceKind:
        return "rss"

    @override
    async def fetch(
        self, ctx: AbstractContext, source: Source
    ) -> OnSuccess[list[SourceItem]]:
        self.started.set()

        if self.hold:
            await self.release.wait()

        return []


def gated(world: World) -> GatedAdapter:
    adapter = GatedAdapter()
    world.adapters[adapter.kind] = adapter

    return adapter


@pytest.fixture
def gate(world: World) -> GatedAdapter:
    return gated(world)


@pytest.fixture
async def client(world: World) -> AsyncGenerator[httpx.AsyncClient]:
    async with api_client(world) as opened:
        yield opened


__all__ = ["no_secret_leaves"]
