"""The embedding stage is a loop over batches that must end. Boundary values on the
batch size show how many requests are made, and a repository that drops what it is
given shows that the loop stops instead of embedding the same items for ever."""

import logging
from collections.abc import Sequence
from datetime import timedelta

import numpy
import pytest

from app.models import SourceItem
from app.pipeline import embed
from app.repositories import ItemRepository
from app.vectors import Vector
from tests.fakes.adapters import make_item
from tests.fakes.world import World
from tests.integration.conftest import store


def _items(world: World, count: int) -> list[SourceItem]:
    return [
        make_item(
            "alpha",
            f"p{index:03d}",
            published_at=world.clock.now() - timedelta(minutes=index),
        )
        for index in range(count)
    ]


class TestBatches:
    @pytest.mark.parametrize(
        ("items", "requests"),
        [(0, []), (1, [1]), (49, [49]), (50, [50]), (51, [50, 1]), (101, [50, 50, 1])],
    )
    async def test_fifty_items_go_into_one_request(
        self, world: World, items: int, requests: list[int]
    ) -> None:
        await store(world, _items(world, items))

        embedded = await embed.embed_pending_items(world.ctx)

        assert embedded == items
        assert [len(call) for call in world.embeddings.calls] == requests
        assert await world.ctx.items.list_unembedded(limit=1000) == []

    @pytest.mark.parametrize("batch_size", [0, -3, 1])
    async def test_a_batch_size_under_one_is_one(
        self, world: World, batch_size: int
    ) -> None:
        await store(world, _items(world, 2))

        embedded = await embed.embed_pending_items(world.ctx, batch_size=batch_size)

        assert embedded == 2
        assert [len(call) for call in world.embeddings.calls] == [1, 1]

    async def test_a_second_run_has_nothing_to_do(self, world: World) -> None:
        await store(world, _items(world, 3))
        await embed.embed_pending_items(world.ctx)
        world.embeddings.calls.clear()

        assert await embed.embed_pending_items(world.ctx) == 0
        assert world.embeddings.calls == []

    async def test_each_item_gets_the_vector_of_its_own_text(
        self, world: World
    ) -> None:
        items = _items(world, 5)
        await store(world, items)

        await embed.embed_pending_items(world.ctx, batch_size=2)

        for item in items:
            stored = await world.ctx.items.find_embedding(item.id)
            expected = world.embeddings.vector_for(embed.build_embedding_text(item))
            assert stored is not None
            assert numpy.array_equal(stored, expected)

    async def test_newer_items_are_embedded_first(self, world: World) -> None:
        items = _items(world, 3)
        await store(world, list(reversed(items)))

        await embed.embed_pending_items(world.ctx, batch_size=1)

        assert [call[0] for call in world.embeddings.calls] == [
            embed.build_embedding_text(item) for item in items
        ]


class TestLoopGuard:
    async def test_items_that_stay_in_the_queue_stop_the_loop(
        self,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        async def drop(
            self: ItemRepository, vectors: Sequence[tuple[str, Vector]]
        ) -> None:
            return None

        monkeypatch.setattr(ItemRepository, "store_embeddings", drop)
        await store(world, _items(world, 3))

        with caplog.at_level(logging.ERROR, logger="app.pipeline.embed"):
            await embed.embed_pending_items(world.ctx, batch_size=2)

        assert [len(call) for call in world.embeddings.calls] == [2]

        assert [record.getMessage() for record in caplog.records] == [
            "Items did not leave the unembedded set after being stored; stopping."
        ]


class TestEmbeddingText:
    @pytest.mark.parametrize(
        ("length", "kept"), [(1499, 1499), (1500, 1500), (1501, 1500)]
    )
    def test_the_text_is_the_title_and_the_first_1500_characters(
        self, world: World, length: int, kept: int
    ) -> None:
        item = make_item(
            "alpha",
            "long",
            title="A title",
            text="x" * length,
            published_at=world.clock.now(),
        )

        assert embed.build_embedding_text(item) == "A title\n" + "x" * kept
