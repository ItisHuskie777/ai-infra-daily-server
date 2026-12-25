"""The default sources are data, so they are checked by inspection rules written as
tests: every seed must be storable, fetchable by a registered adapter and inside the
weight range, and seeding twice must add nothing (FR1.4)."""

from urllib.parse import urlsplit

import pytest

from app.models import SOURCE_WEIGHT_MAX
from app.models import SOURCE_WEIGHT_MIN
from app.models import RssConfig
from app.models import SourceCategory
from app.sources import registry
from app.sources import seeds
from tests.fakes.world import World
from tests.fakes.world import build_world


class TestDefaultSources:
    def test_every_id_is_used_once(self) -> None:
        ids = [source.id for source in seeds.DEFAULT_SOURCES]

        assert len(ids) == len(set(ids))
        assert len(ids) >= 40

    def test_every_kind_has_an_adapter(self) -> None:
        kinds = {source.kind for source in seeds.DEFAULT_SOURCES}

        assert kinds <= set(registry.ADAPTERS)
        assert all(kind == adapter.kind for kind, adapter in registry.ADAPTERS.items())

    def test_every_weight_is_inside_the_range_and_follows_the_category(self) -> None:
        by_category = {
            SourceCategory.AUTHOR: 1.3,
            SourceCategory.VENDOR: 1.1,
            SourceCategory.COMMUNITY: 1.0,
            SourceCategory.MEDIA: 0.9,
            SourceCategory.PAPER: 0.8,
        }

        for source in seeds.DEFAULT_SOURCES:
            assert SOURCE_WEIGHT_MIN <= source.weight <= SOURCE_WEIGHT_MAX
            assert source.weight == by_category[source.category]

    def test_every_feed_address_is_a_web_address_with_a_host(self) -> None:
        feeds = [
            source.config.url
            for source in seeds.DEFAULT_SOURCES
            if isinstance(source.config, RssConfig)
        ]

        assert len(feeds) > 0

        for url in feeds:
            parts = urlsplit(url)
            assert parts.scheme in {"http", "https"}
            assert parts.hostname

    def test_sources_that_need_a_login_start_switched_off(self) -> None:
        behind_a_login = [
            source
            for source in seeds.DEFAULT_SOURCES
            if source.kind in {"x", "xiaohongshu"}
        ]

        assert len(behind_a_login) > 0

        assert [source.enabled for source in behind_a_login] == [False] * len(
            behind_a_login
        )


@pytest.mark.requirement("FR1.4")
class TestSeeding:
    async def test_the_first_seeding_adds_every_source_and_the_second_none(
        self, world: World
    ) -> None:
        # The world seeded once while it was built.
        stored = await world.ctx.sources.list_all()

        again = await seeds.seed_default_sources(world.ctx)

        assert again == 0
        assert len(stored) == len(seeds.DEFAULT_SOURCES) + 3
        assert await world.ctx.sources.list_all() == stored
        # Nothing differs from the seeds, so no row is rewritten either.
        rows = await world.database.fetch_all("SELECT DISTINCT updated_at FROM sources")
        assert len(rows) == 1

    async def test_seeding_again_keeps_every_source_switched_off(
        self, world: World
    ) -> None:
        await seeds.seed_default_sources(world.ctx)

        enabled = await world.ctx.sources.list_enabled()

        assert [source.id for source in enabled] == ["alpha", "beta", "gamma"]

    async def test_a_fresh_database_gets_every_default_source(self) -> None:
        world = await build_world(sources=())
        await world.database.execute("DELETE FROM sources")

        added = await seeds.seed_default_sources(world.ctx)

        stored = await world.ctx.sources.list_all()
        assert added == len(seeds.DEFAULT_SOURCES)
        assert stored == sorted(seeds.DEFAULT_SOURCES, key=lambda source: source.id)
        await world.close()
