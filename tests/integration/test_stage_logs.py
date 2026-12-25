"""The records of the embed, cluster and threads stages that are part of the log
contract (`tests/contracts/log_records.py`).

Two of them say that a stored row points at something that is gone: an item at an
event, an event at a thread. The schema forbids that with foreign keys, so the tests
switch the keys off to plant such a row, as a restored or hand-edited database could
hold one. A third names an event id the threads stage was handed and did not find.
The others are the stop of the embed loop, the two records the tests of FR2.3 read
as instrumentation, and the record of a pin the
owner changed."""

from collections.abc import Sequence
from datetime import timedelta

import pytest

from app.models import SourceItem
from app.models import Thread
from app.pipeline import cluster
from app.pipeline import embed
from app.pipeline import threads
from app.repositories.items import ItemRepository
from app.result import is_error
from app.vectors import Vector
from tests.fakes.adapters import make_item
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import unit
from tests.fakes.world import World
from tests.instrumentation import logs
from tests.integration.conftest import event_of
from tests.integration.conftest import make_event
from tests.integration.conftest import store

_GONE_EVENT = "evt-gone"
_GONE_THREAD = "thr-gone"


def _item(world: World, source: str, slug: str, *, hours_old: float = 1) -> SourceItem:
    return make_item(
        source, slug, published_at=world.clock.now() - timedelta(hours=hours_old)
    )


async def _without_foreign_keys(world: World, sql: str, *params: object) -> None:
    await world.database.execute("PRAGMA foreign_keys = OFF")
    await world.database.execute(sql, params)
    await world.database.execute("PRAGMA foreign_keys = ON")


class TestEmbed:
    async def test_the_stop_of_the_loop_says_at_which_batch_it_stopped(
        self,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Two batches are stored and the vectors of the third are dropped, so the
        fourth request for pending items returns the third batch again."""

        store_embeddings = ItemRepository.store_embeddings
        calls = 0

        async def drop_the_third(
            self: ItemRepository, vectors: Sequence[tuple[str, Vector]]
        ) -> None:
            nonlocal calls
            calls += 1

            if calls < 3:
                await store_embeddings(self, vectors)

        monkeypatch.setattr(ItemRepository, "store_embeddings", drop_the_third)

        await store(
            world,
            [_item(world, "alpha", f"p{index}", hours_old=index) for index in range(6)],
        )

        await embed.embed_pending_items(world.ctx, batch_size=2)

        assert [len(call) for call in world.embeddings.calls] == [2, 2, 2]

        assert logs.interface_record(
            caplog,
            "Items did not leave the unembedded set after being stored; stopping.",
        ) == {"batch": 4}


@pytest.mark.requirement("FR2.3")
class TestCluster:
    async def test_an_item_whose_nearest_event_is_gone_is_named_and_placed_afresh(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        old = _item(world, "alpha", "old", hours_old=2)
        new = _item(world, "beta", "new")
        await store(world, [old, new], [unit(0), planted(0.9)])

        await _without_foreign_keys(
            world, "UPDATE items SET event_id = ? WHERE id = ?", _GONE_EVENT, old.id
        )

        outcome = await cluster.cluster_recent_items(world.ctx)

        assert logs.interface_record(
            caplog, "Item refers to a missing event; placing it afresh."
        ) == {"item_id": new.id, "event_id": _GONE_EVENT}

        assert outcome.created == (cluster.event_id_for(new.id),)
        assert await event_of(world, new) == cluster.event_id_for(new.id)

    async def test_a_near_duplicate_is_logged_with_its_event_and_similarity(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level("INFO", logger="app.pipeline.cluster")
        first = _item(world, "alpha", "first", hours_old=2)
        second = _item(world, "beta", "second")
        await store(world, [first, second], [unit(0), planted(0.9637)])

        await cluster.cluster_recent_items(world.ctx)

        assert logs.interface_record(
            caplog, "Item is a near-duplicate of an event member (FR2.3)."
        ) == {
            "item_id": second.id,
            "event_id": cluster.event_id_for(first.id),
            "score": 0.9637,
        }

    async def test_the_end_of_the_stage_counts_items_events_and_near_duplicates(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Three events exist. Seven items arrive: two start events of their own,
        four are near-duplicates spread over two of the old events, and one joins
        the third old event at a lower similarity."""

        caplog.set_level("INFO", logger="app.pipeline.cluster")
        old = [_item(world, "alpha", f"old{axis}", hours_old=3) for axis in range(3)]
        await store(world, old, [unit(axis) for axis in range(3)])
        await cluster.cluster_recent_items(world.ctx)
        caplog.clear()

        arrivals = {
            "own-a": unit(3),
            "own-b": unit(4),
            "dup-a": planted(0.96, base=0, other=10),
            "dup-b": planted(0.97, base=0, other=11),
            "dup-c": planted(0.98, base=1, other=12),
            "dup-d": planted(0.99, base=1, other=13),
            "join": planted(0.9, base=2, other=14),
        }

        await store(
            world,
            [_item(world, "beta", slug) for slug in arrivals],
            list(arrivals.values()),
        )

        outcome = await cluster.cluster_recent_items(world.ctx)

        assert logs.interface_record(caplog, "Clustered recent items.") == {
            "items": 7,
            "events_created": 2,
            "events_updated": 3,
            "near_duplicates": 4,
        }

        assert (len(outcome.created), len(outcome.updated)) == (2, 3)

        assert (
            len(
                logs.interface_records(
                    caplog, "Item is a near-duplicate of an event member (FR2.3)."
                )
            )
            == 4
        )


@pytest.mark.requirement("FR4.1")
class TestThreads:
    async def test_an_event_id_that_is_not_stored_is_named(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        await make_event(world, "evt-known", [_item(world, "alpha", "known")])

        linked = await threads.link_events_to_threads(
            world.ctx, ["evt-missing", "evt-known", "evt-missing"]
        )

        assert linked == 1

        assert logs.interface_record(caplog, "Event to link was not found.") == {
            "event_id": "evt-missing"
        }

    async def test_an_event_whose_thread_is_gone_is_named_and_linked_again(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        await make_event(world, "evt-orphan", [_item(world, "alpha", "orphan")])

        await _without_foreign_keys(
            world,
            "UPDATE events SET thread_id = ? WHERE id = ?",
            _GONE_THREAD,
            "evt-orphan",
        )

        linked = await threads.link_events_to_threads(world.ctx, ["evt-orphan"])

        assert logs.interface_record(
            caplog, "Event refers to a missing thread; relinking it."
        ) == {"event_id": "evt-orphan", "thread_id": _GONE_THREAD}

        assert linked == 1
        found = await world.ctx.events.find_by_id("evt-orphan")
        assert not is_error(found)
        assert found.thread_id not in {None, _GONE_THREAD}

    async def test_a_pin_and_its_removal_are_each_recorded(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level("INFO", logger="app.pipeline.threads")

        await world.ctx.threads.create(
            Thread(
                id="thr-followed",
                title="Vllm release adds batching",
                first_seen_at=world.clock.now(),
                last_seen_at=world.clock.now(),
                day_count=1,
                pinned=False,
                pinned_query=None,
            )
        )

        await threads.set_pinned(world.ctx, "thr-followed", pinned=True)
        await threads.set_pinned(world.ctx, "thr-followed", pinned=False)

        assert logs.interface_records(caplog, "Thread pin changed.") == [
            {"thread_id": "thr-followed", "pinned": True},
            {"thread_id": "thr-followed", "pinned": False},
        ]

    async def test_a_pin_of_an_unknown_thread_is_not_recorded(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level("INFO", logger="app.pipeline.threads")

        assert is_error(await threads.set_pinned(world.ctx, "thr-nope", pinned=True))
        assert logs.interface_records(caplog, "Thread pin changed.") == []
