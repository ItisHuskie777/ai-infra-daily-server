"""Linking events into multi-day threads (FR4.1, FR4.2) is tested against the real
repositories with planted vectors: boundary values on the similarity threshold, on the
local midnight that starts a new day of a story and on the seven days after which a
thread goes quiet, plus a fault injected between the two writes that create a thread."""

from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from app.models import DigestStyle
from app.models import Event
from app.models import Profile
from app.models import Thread
from app.pipeline import embed
from app.pipeline import threads
from app.result import is_error
from app.vectors import Vector
from tests.fakes.adapters import make_item
from tests.fakes.database import InjectedFault
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import unit
from tests.fakes.world import World
from tests.integration.conftest import make_event


async def _event(
    world: World,
    number: int,
    vector: Vector | None,
    *,
    title: str | None = None,
    story: str | None = None,
) -> Event:
    """An event with one item, created at the clock's time."""

    item = make_item(
        "alpha",
        f"post-{number}",
        title=title,
        story=story,
        published_at=world.clock.now(),
    )

    event = await make_event(
        world, f"evt-{number:032x}", [item], title=title or f"Event {number}"
    )

    if vector is not None:
        await world.ctx.items.store_embeddings([(item.id, vector)])

    return event


async def _thread_of(world: World, event: Event) -> Thread:
    found = await world.ctx.events.find_by_id(event.id)
    assert not is_error(found)
    assert found.thread_id is not None
    thread = await world.ctx.threads.find_by_id(found.thread_id)
    assert not is_error(thread)

    return thread


async def _link(world: World, *events: Event) -> int:
    return await threads.link_events_to_threads(
        world.ctx, [event.id for event in events]
    )


@pytest.mark.requirement("FR4.1")
class TestNewThread:
    async def test_an_event_like_no_thread_starts_one(self, world: World) -> None:
        event = await _event(world, 1, unit(0))

        linked = await _link(world, event)

        thread = await _thread_of(world, event)
        assert linked == 1

        assert thread == Thread(
            id=f"thr-{1:032x}",
            title="Event 1",
            first_seen_at=world.clock.now(),
            last_seen_at=world.clock.now(),
            day_count=1,
            pinned=False,
            pinned_query=None,
        )

    async def test_an_unknown_event_id_is_skipped(self, world: World) -> None:
        event = await _event(world, 1, unit(0))

        linked = await threads.link_events_to_threads(
            world.ctx, ["evt-missing", event.id, event.id]
        )

        assert linked == 1

    async def test_nothing_to_link_links_nothing(self, world: World) -> None:
        assert await threads.link_events_to_threads(world.ctx, []) == 0
        assert world.embeddings.calls == []

    async def test_two_like_events_in_one_call_share_the_new_thread(
        self, world: World
    ) -> None:
        first = await _event(world, 1, unit(0))
        second = await _event(world, 2, planted(0.9))
        third = await _event(world, 3, unit(7))

        linked = await _link(world, first, second, third)

        assert linked == 3
        assert (await _thread_of(world, second)).id == f"thr-{1:032x}"
        assert (await _thread_of(world, third)).id == f"thr-{3:032x}"
        assert (await _thread_of(world, first)).day_count == 1

    async def test_an_event_without_a_stored_vector_is_embedded_from_its_text(
        self, world: World
    ) -> None:
        first = await _event(world, 1, None, story="same")
        centroid = await world.ctx.items.find_by_ids([first.centroid_item_id or ""])

        await world.ctx.items.store_embeddings(
            [
                (
                    centroid[0].id,
                    world.embeddings.vector_for(
                        embed.build_embedding_text(centroid[0])
                    ),
                )
            ]
        )

        await _link(world, first)
        second = await _event(world, 2, None, story="same")
        other = await _event(world, 3, None, story="other")
        world.embeddings.calls.clear()

        await _link(world, second, other)

        assert (await _thread_of(world, second)).id == f"thr-{1:032x}"
        assert (await _thread_of(world, other)).id == f"thr-{3:032x}"
        # No thread lacks a vector, then one request for each event's own text.
        assert [len(call) for call in world.embeddings.calls] == [0, 1, 1]
        assert world.embeddings.calls[1][0].startswith("Report post-2 from alpha\n")


@pytest.mark.requirement("FR4.1")
class TestThreshold:
    @pytest.mark.parametrize(("cosine", "joins"), [(0.715, False), (0.725, True)])
    async def test_an_event_joins_a_thread_from_072_on(
        self, world: World, cosine: float, joins: bool
    ) -> None:
        first = await _event(world, 1, unit(0))
        await _link(world, first)
        second = await _event(world, 2, planted(cosine))

        await _link(world, second)

        same = (await _thread_of(world, second)).id == (
            await _thread_of(world, first)
        ).id

        assert same is joins

    async def test_an_event_joins_the_most_similar_thread(self, world: World) -> None:
        far = await _event(world, 1, unit(0))
        near = await _event(world, 2, unit(2))
        await _link(world, far, near)
        vector = (0.73 * unit(0) + 0.68 * unit(2)).astype("float32")
        late = await _event(world, 3, vector)

        await _link(world, late)

        assert (await _thread_of(world, late)).id == f"thr-{1:032x}"

    async def test_a_thread_is_compared_by_its_latest_event(self, world: World) -> None:
        first = await _event(world, 1, unit(0))
        await _link(world, first)
        world.clock.advance(timedelta(hours=1))
        drifted = await _event(world, 2, planted(0.75))
        await _link(world, drifted)
        world.clock.advance(timedelta(hours=1))
        # Close to the second event of the thread and far from the first.
        follow_up = await _event(world, 3, planted(0.3))

        await _link(world, follow_up)

        assert (await _thread_of(world, follow_up)).id == f"thr-{1:032x}"


@pytest.mark.requirement("FR4.1")
class TestDayCount:
    async def _two_reports(
        self, world: World, first_at: datetime, second_at: datetime
    ) -> Thread:
        world.clock.set(first_at)
        first = await _event(world, 1, unit(0))
        await _link(world, first)
        world.clock.set(second_at)
        second = await _event(world, 2, planted(0.9))
        await _link(world, second)

        return await _thread_of(world, second)

    async def test_a_report_on_the_next_local_day_is_day_two(
        self, world: World
    ) -> None:
        thread = await self._two_reports(
            world,
            datetime(2026, 11, 2, 23, 59, tzinfo=UTC),
            datetime(2026, 11, 3, 0, 1, tzinfo=UTC),
        )

        assert thread.day_count == 2
        assert thread.first_seen_at == datetime(2026, 11, 2, 23, 59, tzinfo=UTC)
        assert thread.last_seen_at == datetime(2026, 11, 3, 0, 1, tzinfo=UTC)

    async def test_a_second_report_on_the_same_local_day_stays_day_one(
        self, world: World
    ) -> None:
        thread = await self._two_reports(
            world,
            datetime(2026, 11, 2, 0, 1, tzinfo=UTC),
            datetime(2026, 11, 2, 23, 59, tzinfo=UTC),
        )

        assert thread.day_count == 1
        assert thread.last_seen_at == datetime(2026, 11, 2, 23, 59, tzinfo=UTC)

    async def test_the_day_is_the_owners_local_day(self, world: World) -> None:
        await world.ctx.preferences.save_profile(
            Profile(
                email="owner@example.org",
                timezone="America/New_York",
                delivery_hour=8,
                digest_style=DigestStyle.BALANCED,
            ),
            now=world.clock.now(),
        )

        # Either side of midnight UTC is one evening in New York.
        thread = await self._two_reports(
            world,
            datetime(2026, 11, 2, 23, 59, tzinfo=UTC),
            datetime(2026, 11, 3, 0, 1, tzinfo=UTC),
        )

        assert thread.day_count == 1

    async def test_an_event_already_in_the_thread_counts_a_new_day_once(
        self, world: World
    ) -> None:
        world.clock.set(datetime(2026, 11, 2, 10, 0, tzinfo=UTC))
        event = await _event(world, 1, unit(0))
        await _link(world, event)
        world.clock.set(datetime(2026, 11, 3, 10, 0, tzinfo=UTC))
        touched = event.model_copy(update={"updated_at": world.clock.now()})

        await world.ctx.events.update(
            touched.model_copy(update={"thread_id": f"thr-{1:032x}"})
        )

        world.embeddings.calls.clear()

        first = await _link(world, event)
        second = await _link(world, event)

        thread = await _thread_of(world, event)
        assert (first, second) == (1, 1)
        assert thread.day_count == 2
        assert thread.last_seen_at == world.clock.now()
        # No model call is needed for an event that already has its thread.
        assert world.embeddings.calls == []


@pytest.mark.requirement("FR4.2")
class TestPinnedThreads:
    async def _pinned(self, world: World) -> Thread:
        first = await _event(world, 1, unit(0), title="Vllm release adds batching")
        await _link(world, first)
        pinned = await threads.set_pinned(world.ctx, f"thr-{1:032x}", pinned=True)
        assert not is_error(pinned)

        return pinned

    async def test_pinning_stores_the_keywords_of_the_title(self, world: World) -> None:
        pinned = await self._pinned(world)

        stored = await world.ctx.threads.find_by_id(pinned.id)
        assert pinned.pinned is True
        assert pinned.pinned_query == "vllm release adds"
        assert stored == pinned

    async def test_unpinning_clears_the_query(self, world: World) -> None:
        pinned = await self._pinned(world)

        unpinned = await threads.set_pinned(world.ctx, pinned.id, pinned=False)

        assert not is_error(unpinned)
        assert (unpinned.pinned, unpinned.pinned_query) == (False, None)
        assert await world.ctx.threads.find_by_id(pinned.id) == unpinned

    async def test_pinning_an_unknown_thread_is_an_error(self, world: World) -> None:
        assert is_error(await threads.set_pinned(world.ctx, "thr-nope", pinned=True))

    async def test_a_keyword_match_wins_over_a_more_similar_thread(
        self, world: World
    ) -> None:
        pinned = await self._pinned(world)
        twin = await _event(world, 2, unit(5))
        await _link(world, twin)
        world.clock.advance(timedelta(days=1))
        # The vector is that of the other thread; the title matches the pin.
        event = await _event(world, 3, unit(5), title="Another VLLM release is out")

        linked = await _link(world, event)

        thread = await _thread_of(world, event)
        assert linked == 1
        assert thread.id == pinned.id
        assert thread.day_count == 2
        assert thread.pinned is True

    async def test_one_keyword_of_three_is_not_a_match(self, world: World) -> None:
        pinned = await self._pinned(world)
        event = await _event(world, 3, unit(5), title="A release of something else")

        await _link(world, event)

        assert (await _thread_of(world, event)).id != pinned.id

    @pytest.mark.parametrize(
        ("quiet_for", "matches"),
        [(timedelta(days=7), True), (timedelta(days=7, seconds=1), False)],
    )
    async def test_a_pin_lapses_after_seven_quiet_days(
        self, world: World, quiet_for: timedelta, matches: bool
    ) -> None:
        pinned = await self._pinned(world)
        world.clock.advance(quiet_for)
        event = await _event(world, 3, unit(5), title="Another VLLM release is out")

        await _link(world, event)

        assert ((await _thread_of(world, event)).id == pinned.id) is matches

    @pytest.mark.parametrize(
        ("quiet_for", "joins"),
        [(timedelta(days=7), True), (timedelta(days=7, seconds=1), False)],
    )
    async def test_a_thread_takes_no_event_after_seven_quiet_days(
        self, world: World, quiet_for: timedelta, joins: bool
    ) -> None:
        first = await _event(world, 1, unit(0))
        await _link(world, first)
        world.clock.advance(quiet_for)
        second = await _event(world, 2, unit(0))

        await _link(world, second)

        same = (await _thread_of(world, second)).id == f"thr-{1:032x}"
        assert same is joins


class TestRetry:
    async def test_a_run_that_died_after_creating_the_thread_reuses_it(
        self, world: World
    ) -> None:
        event = await _event(world, 1, unit(0))
        # The thread row is the first write, the link from the event the second.
        world.database.fail_at(2)

        with pytest.raises(InjectedFault, match="write"):
            await _link(world, event)

        linked = await _link(world, event)

        rows = await world.database.fetch_all("SELECT id, day_count FROM threads")
        assert linked == 1
        assert rows == [{"id": f"thr-{1:032x}", "day_count": 1}]
        assert (await _thread_of(world, event)).id == f"thr-{1:032x}"
