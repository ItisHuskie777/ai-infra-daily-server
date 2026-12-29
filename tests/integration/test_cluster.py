"""Clustering (FR3.1) has thresholds and time limits but no expected output for real
text. The thresholds are tested with boundary values on planted vectors, the time
limits with a stepped clock, and the grouping as a whole with metamorphic relations:
changes to the input that must not change the partition."""

import asyncio
import logging
from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.models import SourceCategory
from app.models import SourceItem
from app.pipeline import cluster
from app.pipeline import embed
from tests.fakes.adapters import make_item
from tests.fakes.database import InjectedFault
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import unit
from tests.fakes.world import World
from tests.fakes.world import build_world
from tests.integration.conftest import event_of
from tests.integration.conftest import partition
from tests.integration.conftest import store

# NOTE: Vectors are float32, so a planted cosine is exact only to about 1e-7. The
# boundary cases stay 0.005 away from each threshold instead of sitting on it.
_UNDER_EVENT, _OVER_EVENT = 0.715, 0.725
_UNDER_SAME_ORIGIN, _OVER_SAME_ORIGIN = 0.795, 0.805


def _item(world: World, source: str, slug: str, *, hours_old: float = 1) -> SourceItem:
    return make_item(
        source, slug, published_at=world.clock.now() - timedelta(hours=hours_old)
    )


async def _pair_is_one_event(
    world: World, first_source: str, second_source: str, cosine: float
) -> bool:
    first = _item(world, first_source, "first", hours_old=2)
    second = _item(world, second_source, "second", hours_old=1)
    await store(world, [first, second], [unit(0), planted(cosine)])
    await cluster.cluster_recent_items(world.ctx)

    return await event_of(world, first) == await event_of(world, second)


@pytest.mark.requirement("FR3.1")
class TestSimilarityThresholds:
    async def test_other_source_just_under_the_threshold_is_a_new_event(
        self, world: World
    ) -> None:
        assert not await _pair_is_one_event(world, "alpha", "beta", _UNDER_EVENT)

    async def test_other_source_just_over_the_threshold_joins(
        self, world: World
    ) -> None:
        assert await _pair_is_one_event(world, "alpha", "beta", _OVER_EVENT)

    async def test_same_source_between_the_two_thresholds_is_a_new_event(
        self, world: World
    ) -> None:
        assert not await _pair_is_one_event(world, "alpha", "alpha", _OVER_EVENT)

    async def test_same_source_just_under_its_threshold_is_a_new_event(
        self, world: World
    ) -> None:
        assert not await _pair_is_one_event(world, "alpha", "alpha", _UNDER_SAME_ORIGIN)

    async def test_same_source_just_over_its_threshold_joins(
        self, world: World
    ) -> None:
        assert await _pair_is_one_event(world, "alpha", "alpha", _OVER_SAME_ORIGIN)

    async def test_two_paper_feeds_count_as_one_origin(self, world: World) -> None:
        await world.add_source("arxiv-a", category=SourceCategory.PAPER)
        await world.add_source("arxiv-b", category=SourceCategory.PAPER)

        assert not await _pair_is_one_event(world, "arxiv-a", "arxiv-b", 0.75)

    async def test_two_paper_feeds_join_over_the_same_origin_threshold(
        self, world: World
    ) -> None:
        await world.add_source("arxiv-a", category=SourceCategory.PAPER)
        await world.add_source("arxiv-b", category=SourceCategory.PAPER)

        assert await _pair_is_one_event(world, "arxiv-a", "arxiv-b", _OVER_SAME_ORIGIN)

    async def test_a_paper_feed_and_a_media_source_are_different_origins(
        self, world: World
    ) -> None:
        await world.add_source("arxiv-a", category=SourceCategory.PAPER)

        assert await _pair_is_one_event(world, "arxiv-a", "alpha", 0.75)

    async def test_an_item_joins_the_most_similar_event(self, world: World) -> None:
        near = _item(world, "alpha", "near", hours_old=3)
        nearer = _item(world, "beta", "nearer", hours_old=2)
        late = _item(world, "gamma", "late", hours_old=1)
        # The two earlier items are orthogonal; the late one clears the threshold
        # for both and is closer to the second.
        late_vector = (0.73 * unit(0) + 0.68 * unit(2)).astype("float32")
        late_vector[5] = (1 - 0.73**2 - 0.68**2) ** 0.5
        await store(world, [near, nearer, late], [unit(2), unit(0), late_vector])

        outcome = await cluster.cluster_recent_items(world.ctx)

        assert len(outcome.created) == 2
        assert await event_of(world, late) == await event_of(world, nearer)
        assert await event_of(world, late) != await event_of(world, near)


@pytest.mark.requirement("FR3.1")
class TestEventOpenHours:
    async def _second_report_joins(self, world: World, after: timedelta) -> bool:
        first = _item(world, "alpha", "first")
        await store(world, [first], [unit(0)])
        await cluster.cluster_recent_items(world.ctx)
        world.clock.advance(after)
        second = _item(world, "beta", "second")
        await store(world, [second], [planted(0.9)])
        outcome = await cluster.cluster_recent_items(world.ctx)
        joined = await event_of(world, first) == await event_of(world, second)
        # The outcome names the event as updated exactly when the item joined it.
        assert (outcome.updated == (cluster.event_id_for(first.id),)) is joined
        assert (outcome.created == ()) is joined

        return joined

    async def test_an_event_one_minute_short_of_36_hours_takes_the_item(
        self, world: World
    ) -> None:
        assert await self._second_report_joins(world, timedelta(hours=35, minutes=59))

    async def test_an_event_exactly_36_hours_old_takes_the_item(
        self, world: World
    ) -> None:
        assert await self._second_report_joins(world, timedelta(hours=36))

    async def test_an_event_one_minute_over_36_hours_is_closed(
        self, world: World
    ) -> None:
        assert not await self._second_report_joins(
            world, timedelta(hours=36, minutes=1)
        )

    async def test_joining_moves_updated_at_and_keeps_created_at(
        self, world: World
    ) -> None:
        first = _item(world, "alpha", "first")
        await store(world, [first], [unit(0)])
        await cluster.cluster_recent_items(world.ctx)
        created_at = world.clock.now()
        world.clock.advance(timedelta(hours=5))
        await store(world, [_item(world, "beta", "second")], [planted(0.9)])
        await cluster.cluster_recent_items(world.ctx)

        event = await world.ctx.events.find_by_id(cluster.event_id_for(first.id))

        assert not isinstance(event, str)
        assert event.created_at == created_at
        assert event.updated_at == world.clock.now()
        assert event.title == first.title
        assert event.centroid_item_id == first.id
        assert len(event.items) == 2


@pytest.mark.requirement("FR3.1")
class TestEventWindow:
    async def test_an_item_published_exactly_72_hours_ago_is_clustered(
        self, world: World
    ) -> None:
        item = _item(world, "alpha", "edge", hours_old=72)
        await store(world, [item], [unit(0)])

        outcome = await cluster.cluster_recent_items(world.ctx)

        assert outcome.created == (cluster.event_id_for(item.id),)
        assert await event_of(world, item) == cluster.event_id_for(item.id)

    async def test_an_item_published_a_second_earlier_is_left_alone(
        self, world: World
    ) -> None:
        item = make_item(
            "alpha",
            "old",
            published_at=world.clock.now() - timedelta(hours=72, seconds=1),
        )

        await store(world, [item], [unit(0)])

        outcome = await cluster.cluster_recent_items(world.ctx)

        assert outcome.created == ()
        assert await event_of(world, item) is None

    async def test_an_item_outside_the_window_attracts_nothing(
        self, world: World
    ) -> None:
        old = _item(world, "alpha", "old", hours_old=1)
        await store(world, [old], [unit(0)])
        await cluster.cluster_recent_items(world.ctx)
        world.clock.advance(timedelta(hours=30))
        # `old` is now 31 hours old in an open event; push the clock so the item
        # falls out of the window while a new, identical report arrives.
        world.clock.advance(timedelta(hours=42))
        new = _item(world, "beta", "new")
        await store(world, [new], [unit(0)])

        await cluster.cluster_recent_items(world.ctx)

        assert await event_of(world, new) == cluster.event_id_for(new.id)

    async def test_an_item_without_a_vector_is_not_clustered(
        self, world: World
    ) -> None:
        item = _item(world, "alpha", "unembedded")
        await store(world, [item])

        outcome = await cluster.cluster_recent_items(world.ctx)

        assert outcome.created == ()
        assert await event_of(world, item) is None

    async def test_an_empty_window_gives_an_empty_outcome(self, world: World) -> None:
        outcome = await cluster.cluster_recent_items(world.ctx)

        assert outcome == cluster.ClusterOutcome(
            at=world.clock.now(), created=(), updated=()
        )


@pytest.mark.requirement("FR2.3")
class TestNearDuplicateLog:
    async def _messages(
        self, world: World, cosine: float, caplog: pytest.LogCaptureFixture
    ) -> list[str]:
        first = _item(world, "alpha", "first", hours_old=2)
        second = _item(world, "beta", "second", hours_old=1)
        await store(world, [first, second], [unit(0), planted(cosine)])

        with caplog.at_level(logging.DEBUG, logger="app.pipeline.cluster"):
            await cluster.cluster_recent_items(world.ctx)

        return [record.getMessage() for record in caplog.records]

    async def test_a_cosine_over_095_is_logged_as_a_near_duplicate(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        messages = await self._messages(world, 0.955, caplog)

        assert "Item is a near-duplicate of an event member (FR2.3)." in messages
        summary = next(r for r in caplog.records if r.getMessage().startswith("Clust"))
        assert summary.__dict__["near_duplicates"] == 1
        assert summary.__dict__["items"] == 2
        assert summary.__dict__["events_created"] == 1

    async def test_a_cosine_under_095_is_an_ordinary_join(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        messages = await self._messages(world, 0.945, caplog)

        assert "Item is a near-duplicate of an event member (FR2.3)." not in messages
        assert "Assigned item to event." in messages
        summary = next(r for r in caplog.records if r.getMessage().startswith("Clust"))
        assert summary.__dict__["near_duplicates"] == 0


class TestRetry:
    async def test_the_event_id_comes_from_the_first_item(self, world: World) -> None:
        item = _item(world, "alpha", "only")
        await store(world, [item], [unit(0)])

        outcome = await cluster.cluster_recent_items(world.ctx)

        assert outcome.created == (f"evt-{item.id[:32]}",)

    async def test_a_run_that_died_while_storing_converges_on_the_same_events(
        self, world: World
    ) -> None:
        first = _item(world, "alpha", "first", hours_old=2)
        second = _item(world, "beta", "second", hours_old=1)
        await store(world, [first, second], [unit(0), unit(1)])
        # The second write of the stage is the second event row: one event exists
        # and no item points at it yet.
        world.database.fail_at(2)

        with pytest.raises(InjectedFault, match="write"):
            await cluster.cluster_recent_items(world.ctx)

        assert await partition(world) == set()

        outcome = await cluster.cluster_recent_items(world.ctx)

        assert outcome.created == (cluster.event_id_for(second.id),)
        assert outcome.updated == (cluster.event_id_for(first.id),)

        assert await partition(world) == {
            frozenset({first.id}),
            frozenset({second.id}),
        }

        events = await world.database.fetch_all("SELECT id FROM events")
        assert len(events) == 2


# One generated case: for each item, the story it reports and the source it is from.
_cases = st.lists(
    st.tuples(st.integers(0, 3), st.sampled_from(["alpha", "beta", "gamma"])),
    min_size=1,
    max_size=8,
)


def _generated(world: World, case: list[tuple[int, str]]) -> list[SourceItem]:
    return [
        make_item(
            source,
            f"gen-{index}",
            story=f"s{story}",
            published_at=world.clock.now() - timedelta(minutes=10 * (index + 1)),
        )
        for index, (story, source) in enumerate(case)
    ]


async def _clustered(world: World, items: list[SourceItem]) -> set[frozenset[str]]:
    vectors = [
        world.embeddings.vector_for(embed.build_embedding_text(item)) for item in items
    ]

    await store(world, items, vectors)
    await cluster.cluster_recent_items(world.ctx)

    return await partition(world)


@pytest.mark.requirement("FR3.1")
class TestMetamorphicRelations:
    @given(case=_cases)
    def test_clustering_twice_changes_nothing(
        self, case: list[tuple[int, str]]
    ) -> None:
        async def scenario() -> None:
            world = await build_world()
            first = await _clustered(world, _generated(world, case))
            again = await cluster.cluster_recent_items(world.ctx)

            assert again == cluster.ClusterOutcome(
                at=world.clock.now(), created=(), updated=()
            )

            assert await partition(world) == first
            await world.close()

        asyncio.run(scenario())

    @given(case=_cases, data=st.data())
    def test_an_exact_copy_from_another_source_adds_no_event(
        self, case: list[tuple[int, str]], data: st.DataObject
    ) -> None:
        copied = data.draw(st.integers(0, len(case) - 1))

        async def scenario() -> None:
            plain = await build_world()
            before = await _clustered(plain, _generated(plain, case))
            await plain.close()

            world = await build_world()
            await world.add_source("mirror")
            items = _generated(world, case)
            original = items[copied]

            copy = make_item(
                "mirror",
                "copy",
                title=original.title,
                text=original.text,
                published_at=original.published_at,
            )

            after = await _clustered(world, [*items, copy])

            assert len(after) == len(before)
            assert {group - {copy.id} for group in after} == before
            assert await event_of(world, copy) == await event_of(world, original)
            await world.close()

        asyncio.run(scenario())

    @given(case=_cases, data=st.data())
    def test_insertion_order_does_not_change_the_partition(
        self, case: list[tuple[int, str]], data: st.DataObject
    ) -> None:
        order = data.draw(st.permutations(range(len(case))))

        async def scenario() -> None:
            plain = await build_world()
            expected = await _clustered(plain, _generated(plain, case))
            await plain.close()

            world = await build_world()
            items = _generated(world, case)
            shuffled = await _clustered(world, [items[index] for index in order])

            assert shuffled == expected
            await world.close()

        asyncio.run(scenario())

    @given(case=_cases)
    def test_items_of_one_story_share_an_event_and_stories_stay_apart(
        self, case: list[tuple[int, str]]
    ) -> None:
        async def scenario() -> None:
            world = await build_world()
            items = _generated(world, case)
            groups = await _clustered(world, items)
            by_story: dict[int, set[str]] = {}

            for (story, _source), item in zip(case, items, strict=True):
                by_story.setdefault(story, set()).add(item.id)

            assert groups == {frozenset(members) for members in by_story.values()}
            await world.close()

        asyncio.run(scenario())
