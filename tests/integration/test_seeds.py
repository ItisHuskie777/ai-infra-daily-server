"""The default sources are data, so they are checked by inspection rules written as
tests: every seed must be storable, fetchable by a registered adapter and inside the
weight range, and seeding twice must add nothing (FR1.4)."""

from urllib.parse import urlsplit

import pytest

from app.content import source_policy
from app.models import SOURCE_WEIGHT_MAX
from app.models import SOURCE_WEIGHT_MIN
from app.models import RssConfig
from app.models import SourceCategory
from app.sources import registry
from tests.fakes.http import TableHttp
from tests.fakes.world import World
from tests.fakes.world import build_world

SOURCES = source_policy.default_sources()


async def _seed(world: World) -> int:
    return await world.ctx.sources.seed(SOURCES, now=world.clock.now())


class TestDefaultSources:
    def test_every_id_is_used_once(self) -> None:
        ids = [source.id for source in SOURCES]

        assert len(ids) == len(set(ids))
        assert len(ids) >= 40

    def test_every_kind_has_an_adapter(self) -> None:
        adapters = registry.create_adapters(TableHttp(), known=())

        assert {source.kind for source in SOURCES} <= set(adapters)
        assert set(adapters) == set(source_policy.create_adapters())
        assert all(kind == adapter.kind for kind, adapter in adapters.items())

    def test_every_weight_is_inside_the_range_and_follows_the_category(self) -> None:
        by_category = {
            SourceCategory.AUTHOR: 1.3,
            SourceCategory.VENDOR: 1.1,
            SourceCategory.COMMUNITY: 1.0,
            SourceCategory.MEDIA: 0.9,
            SourceCategory.PAPER: 0.8,
        }

        for source in SOURCES:
            assert SOURCE_WEIGHT_MIN <= source.weight <= SOURCE_WEIGHT_MAX
            assert source.weight == by_category[source.category]

    def test_every_feed_address_is_a_web_address_with_a_host(self) -> None:
        feeds = [
            source.config.url
            for source in SOURCES
            if isinstance(source.config, RssConfig)
        ]

        assert len(feeds) > 0

        for url in feeds:
            parts = urlsplit(url)
            assert parts.scheme == "https"
            assert parts.hostname

    def test_no_source_needs_the_login_of_a_person(self) -> None:
        assert {source.kind for source in SOURCES}.isdisjoint({"x", "xiaohongshu"})


@pytest.mark.requirement("FR1.4")
class TestSeeding:
    async def test_the_first_seeding_adds_every_source_and_the_second_none(
        self, world: World
    ) -> None:
        # The world seeded once while it was built.
        stored = await world.ctx.sources.list_all()

        again = await _seed(world)

        assert again == 0
        assert len(stored) == len(SOURCES) + 3
        assert await world.ctx.sources.list_all() == stored
        # Nothing differs from the seeds, so no row is rewritten either.
        rows = await world.database.fetch_all("SELECT DISTINCT updated_at FROM sources")
        assert len(rows) == 1

    async def test_seeding_again_keeps_every_source_switched_off(
        self, world: World
    ) -> None:
        await _seed(world)

        enabled = await world.ctx.sources.list_enabled()

        assert [source.id for source in enabled] == ["alpha", "beta", "gamma"]

    async def test_a_fresh_database_gets_every_default_source(self) -> None:
        world = await build_world(sources=())
        await world.database.execute("DELETE FROM sources")

        added = await _seed(world)

        stored = await world.ctx.sources.list_all()
        assert added == len(SOURCES)
        assert stored == sorted(SOURCES, key=lambda source: source.id)
        await world.close()
