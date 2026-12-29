"""The fetch with the rights of the content run and no more: each statement of it,
from the default sources to a source that rests after it broke a limit."""

from datetime import timedelta

import pytest

from app.adapters.postgres import PostgresDatabase
from app.models import RssConfig
from app.sources import fetch_all
from app.sources._common import FetchError
from tests.fakes import stores
from tests.fakes.adapters import ScriptedAdapter
from tests.fakes.adapters import make_item
from tests.fakes.clock import SteppingClock
from tests.fakes.embeddings import HashEmbeddings
from tests.fakes.http import TableHttp
from tests.fakes.ids import SequentialIds
from tests.fakes.llm import ScriptedLlm
from tests.fakes.pages import DirectPageReader
from tests.fakes.world import START
from tests.fakes.world import StageFakes
from tests.unit.sources.conftest import make_source

pytestmark = [pytest.mark.postgres, pytest.mark.requirement("FR1.5")]


async def test_the_content_role_can_fetch_store_and_let_a_source_rest(
    postgres_url: str,
) -> None:
    name = postgres_url.rpartition("/")[2]

    database = PostgresDatabase(
        stores.address_of(postgres_url, name, role="aid_content")
    )

    adapter = ScriptedAdapter()

    ctx = StageFakes(
        http=TableHttp(),
        pages=DirectPageReader(TableHttp()),
        llm=ScriptedLlm(),
        embeddings=HashEmbeddings(),
        browser=None,
        clock=SteppingClock(START),
        database=database,
        ids=SequentialIds(),
        adapters={"rss": adapter},
    )

    sources = [
        make_source().model_copy(update={"id": source_id})
        for source_id in ("healthy", "hostile")
    ]

    item = make_item("healthy", "a", published_at=START - timedelta(hours=1))
    adapter.give("healthy", [item])
    adapter.fail("hostile", FetchError.OUT_OF_MEMORY)

    try:
        assert await ctx.sources.seed(sources, now=START) == 2

        # A corrected address reaches a source that is stored already.
        moved = make_source(RssConfig(url="https://moved.example.org/feed"))

        await ctx.sources.seed([moved.model_copy(update={"id": "healthy"})], now=START)

        outcomes = [
            await fetch_all.fetch_all(ctx, sources, adapters={"rss": adapter})
            for _ in range(3)
        ]

        # What a run does when most of its sources broke.
        await ctx.sources.forgive(["hostile"], now=START)
        forgiven = await fetch_all.fetch_all(ctx, sources, adapters={"rss": adapter})
        addresses = await ctx.items.list_addresses("healthy", limit=5)
        said = await ctx.items.list_by_addresses([item.canonical_url])
    finally:
        await database.close()

    assert [[health.error for health in outcome.health] for outcome in outcomes] == [
        [None, "out_of_memory"],
        [None, "out_of_memory"],
        [None, "quarantined"],
    ]

    assert forgiven.health[1].error == "out_of_memory"
    assert addresses == [item.canonical_url]
    assert [stored.id for stored in said] == [item.id]
