"""Anybody can name the address of an announcement. The tests put the publisher and
those who name its address in every order, with vectors that have nothing in common, so
that only the address can join them."""

from collections.abc import Sequence
from datetime import timedelta
from itertools import permutations

import pytest

from app import settings
from app.models import Engagement
from app.models import EventWithItems
from app.models import ItemKind
from app.models import SourceCategory
from app.models import SourceItem
from app.pipeline import addresses
from app.pipeline import cluster
from app.result import is_error
from app.sources import normalise
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import unit
from tests.fakes.world import World
from tests.integration.conftest import event_of
from tests.integration.conftest import store

pytestmark = [pytest.mark.requirement("FR2.1"), pytest.mark.requirement("FR3.1")]

_ADDRESS = "https://vendor.example.org/new-model"
_KINDS = {
    "vendor": ItemKind.PRIMARY,
    "stranger": ItemKind.MEDIA,
    "forum": ItemKind.DISCUSSION,
}


def _says(
    world: World, source: str, *, url: str = _ADDRESS, minutes_old: int = 60
) -> SourceItem:
    built = normalise.build_item(
        source_id=source,
        origin=source,
        kind=_KINDS[source],
        url=url,
        title=f"What {source} says",
        text=f"The text of {source}. " * 10,
        published_at=world.clock.now() - timedelta(minutes=minutes_old),
        engagement=Engagement(score=250, comments=90) if source == "forum" else None,
    )

    assert not is_error(built)

    return built


async def _add_sources(world: World) -> None:
    await world.add_source("vendor", category=SourceCategory.VENDOR)
    await world.add_source("stranger")
    await world.add_source("forum", category=SourceCategory.COMMUNITY)


async def _published(world: World, event_id: str | None) -> EventWithItems:
    assert event_id is not None
    event = await world.ctx.events.find_by_id(event_id)
    assert not is_error(event)
    sources = {source.id: source for source in await world.ctx.sources.list_all()}

    return addresses.as_published(event, sources)


async def _assert_is_the_vendors(world: World, items: Sequence[SourceItem]) -> None:
    (event_id,) = {await event_of(world, item) for item in items}
    event = await _published(world, event_id)
    by_source = {item.source_id: item for item in event.items}

    stored = await world.ctx.events.find_by_id(event.id)
    assert not is_error(stored)
    vendor = by_source["vendor"]
    assert (stored.title, stored.centroid_item_id) == (vendor.title, vendor.id)
    assert event.title == "What vendor says"
    assert set(by_source) == {"vendor", "forum"}
    assert vendor.text.startswith("The text of vendor.")
    assert (by_source["forum"].title, by_source["forum"].text) == (event.title, "")
    assert by_source["forum"].engagement == Engagement(score=250, comments=90)


@pytest.mark.parametrize("order", list(permutations(_KINDS)))
class TestWhoeverComesFirst:
    async def test_a_run_apart(self, world: World, order: tuple[str, ...]) -> None:
        await _add_sources(world)
        items: list[SourceItem] = []

        for axis, source in enumerate(order):
            item = _says(world, source)
            await store(world, [item], [unit(axis)])
            await cluster.cluster_recent_items(world.ctx)
            items.append(item)
            world.clock.advance(timedelta(hours=1))

        await _assert_is_the_vendors(world, items)

    async def test_in_one_run(self, world: World, order: tuple[str, ...]) -> None:
        await _add_sources(world)

        items = [
            _says(world, source, minutes_old=60 - position)
            for position, source in enumerate(order)
        ]

        await store(world, items, [unit(axis) for axis in range(len(items))])
        await cluster.cluster_recent_items(world.ctx)

        await _assert_is_the_vendors(world, items)


async def test_the_event_of_a_discussion_is_news_when_the_article_comes(
    world: World,
) -> None:
    await _add_sources(world)
    discussion, article = _says(world, "forum"), _says(world, "vendor")
    await store(world, [discussion], [unit(0)])
    first = await cluster.cluster_recent_items(world.ctx)
    await store(world, [article], [unit(1)])
    second = await cluster.cluster_recent_items(world.ctx)

    assert list(second.created) == []
    assert list(second.updated) == list(first.created)


async def test_a_stranger_who_names_the_address_later_is_no_news(world: World) -> None:
    await _add_sources(world)
    article, claim = _says(world, "vendor"), _says(world, "stranger")
    await store(world, [article], [unit(0)])
    await cluster.cluster_recent_items(world.ctx)
    await store(world, [claim], [unit(1)])
    second = await cluster.cluster_recent_items(world.ctx)

    assert (list(second.created), list(second.updated)) == ([], [])
    assert await event_of(world, claim) == await event_of(world, article)


async def test_the_publisher_is_not_drawn_into_the_event_a_stranger_chose(
    world: World,
) -> None:
    await _add_sources(world)
    claim = _says(world, "stranger", minutes_old=90)
    other = _says(world, "forum", url="https://forum.example.org/other-story")
    await store(world, [claim, other], [unit(0), planted(0.9)])
    await cluster.cluster_recent_items(world.ctx)
    assert await event_of(world, claim) == await event_of(world, other)

    article = _says(world, "vendor")
    await store(world, [article], [unit(5)])
    await cluster.cluster_recent_items(world.ctx)

    assert await event_of(world, claim) == await event_of(world, article)
    left = await _published(world, await event_of(world, other))
    assert [item.source_id for item in left.items] == ["forum"]
    assert left.title == "What forum says"


@pytest.mark.parametrize("runs", [1, 2])
async def test_nothing_joins_the_publisher_for_being_like_what_a_stranger_says(
    world: World, runs: int
) -> None:
    await _add_sources(world)
    article = _says(world, "vendor", minutes_old=60)
    claim = _says(world, "stranger", minutes_old=50)

    lure = _says(
        world, "forum", url="https://forum.example.org/other-story", minutes_old=40
    )

    await store(world, [article, claim], [unit(0), unit(1)])

    if runs == 2:
        await cluster.cluster_recent_items(world.ctx)

    await store(world, [lure], [unit(1)])
    await cluster.cluster_recent_items(world.ctx)

    assert await event_of(world, claim) == await event_of(world, article)
    assert await event_of(world, lure) != await event_of(world, article)


async def test_an_address_that_was_silent_for_long_is_news_again(world: World) -> None:
    await _add_sources(world)
    first = _says(world, "stranger")
    await store(world, [first], [unit(0)])
    await cluster.cluster_recent_items(world.ctx)
    world.clock.advance(timedelta(days=settings.REPEAT_LOOKBACK_DAYS, hours=1))
    again = _says(world, "forum")
    await store(world, [again], [unit(1)])
    await cluster.cluster_recent_items(world.ctx)

    assert await event_of(world, again) != await event_of(world, first)


async def test_one_address_counts_once_however_many_name_it(world: World) -> None:
    await _add_sources(world)
    items = [_says(world, source) for source in _KINDS]
    own = _says(world, "stranger", url="https://stranger.example.org/report")
    await store(world, [*items, own])
    stored = await world.ctx.items.find_by_ids([item.id for item in [*items, own]])

    of_address = [item for item in stored if item.id != own.id]
    assert addresses.coverage(of_address) == {"vendor"}
    assert addresses.coverage(stored) == {"vendor", "stranger"}
