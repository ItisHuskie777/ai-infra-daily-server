"""Each cosine threshold of clustering and thread linking (FR3.1, FR4.1, FR2.3), with
the cosine one 32-bit step either side of it.

The earlier boundary tests stay 0.005 away from a threshold. Here the threshold is
read from the settings and the two nearest cosines a stored vector can have are
planted, so a threshold moved by one step in either direction would show.

No stored cosine equals a threshold as shipped (`tests/unit/test_vectors.py`), so
which of `>=` and `>` the service uses cannot be seen at 0.72. It can be seen when the
threshold is itself a 32-bit float. The last test of each class sets such a threshold,
the 32-bit float nearest to the shipped one, and plants a cosine equal to it: "at
least" includes the threshold."""

import logging
from datetime import UTC
from datetime import timedelta

import numpy
import pytest

from app import settings
from app import vectors
from app.models import Event
from app.models import SourceItem
from app.pipeline import cluster
from app.pipeline import threads
from app.result import is_error
from tests.fakes.adapters import make_item
from tests.fakes.embeddings import planted_exactly
from tests.fakes.embeddings import steps_around
from tests.fakes.embeddings import unit
from tests.fakes.world import World
from tests.integration.conftest import event_of
from tests.integration.conftest import make_event
from tests.integration.conftest import store

_NEAR_DUPLICATE = "Item is a near-duplicate of an event member (FR2.3)."


def _planted(cosine: numpy.float32) -> vectors.Vector:
    """The vector, after checking that the service will see exactly this cosine."""

    vector = planted_exactly(cosine)
    assert vectors.cosine_similarity(vector, unit(0)) == float(cosine)

    return vector


def _as_32_bit(threshold: float) -> float:
    return float(numpy.float32(threshold))


async def _clustered_pair(
    world: World, second_source: str, cosine: numpy.float32
) -> tuple[SourceItem, SourceItem]:
    first = make_item("alpha", "first", published_at=world.clock.now())
    second = make_item(second_source, "second", published_at=world.clock.now())
    await store(world, [first, second], [unit(0), _planted(cosine)])
    await cluster.cluster_recent_items(world.ctx)

    return first, second


async def _is_one_event(
    world: World, second_source: str, cosine: numpy.float32
) -> bool:
    first, second = await _clustered_pair(world, second_source, cosine)

    return await event_of(world, first) == await event_of(world, second)


@pytest.mark.requirement("FR3.1")
class TestEventThreshold:
    async def test_one_step_under_the_threshold_is_a_new_event(
        self, world: World
    ) -> None:
        below, _ = steps_around(settings.EVENT_SIMILARITY_THRESHOLD)

        assert not await _is_one_event(world, "beta", below)

    async def test_the_first_step_not_under_the_threshold_joins(
        self, world: World
    ) -> None:
        _, above = steps_around(settings.EVENT_SIMILARITY_THRESHOLD)

        assert await _is_one_event(world, "beta", above)

    async def test_a_cosine_equal_to_the_threshold_joins(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        threshold = _as_32_bit(settings.EVENT_SIMILARITY_THRESHOLD)
        monkeypatch.setattr(settings, "EVENT_SIMILARITY_THRESHOLD", threshold)
        _, at = steps_around(threshold)

        assert float(at) == threshold
        assert await _is_one_event(world, "beta", at)


@pytest.mark.requirement("FR3.1")
class TestSameOriginThreshold:
    async def test_one_step_under_the_threshold_is_a_new_event(
        self, world: World
    ) -> None:
        below, _ = steps_around(settings.SAME_ORIGIN_SIMILARITY_THRESHOLD)

        assert not await _is_one_event(world, "alpha", below)

    async def test_the_first_step_not_under_the_threshold_joins(
        self, world: World
    ) -> None:
        _, above = steps_around(settings.SAME_ORIGIN_SIMILARITY_THRESHOLD)

        assert await _is_one_event(world, "alpha", above)

    async def test_a_cosine_equal_to_the_threshold_joins(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        threshold = _as_32_bit(settings.SAME_ORIGIN_SIMILARITY_THRESHOLD)
        monkeypatch.setattr(settings, "SAME_ORIGIN_SIMILARITY_THRESHOLD", threshold)
        _, at = steps_around(threshold)

        assert float(at) == threshold
        assert await _is_one_event(world, "alpha", at)


@pytest.mark.requirement("FR2.3")
class TestNearDuplicateThreshold:
    async def _is_logged(
        self, world: World, cosine: numpy.float32, caplog: pytest.LogCaptureFixture
    ) -> bool:
        with caplog.at_level(logging.DEBUG, logger="app.pipeline.cluster"):
            first, second = await _clustered_pair(world, "beta", cosine)

        assert await event_of(world, first) == await event_of(world, second)
        messages = [record.getMessage() for record in caplog.records]
        assert ("Assigned item to event." in messages) != (_NEAR_DUPLICATE in messages)

        return _NEAR_DUPLICATE in messages

    async def test_one_step_under_the_threshold_is_an_ordinary_join(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        below, _ = steps_around(settings.DUPLICATE_SIMILARITY_THRESHOLD)

        assert not await self._is_logged(world, below, caplog)

    async def test_the_first_step_not_under_the_threshold_is_a_near_duplicate(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        _, above = steps_around(settings.DUPLICATE_SIMILARITY_THRESHOLD)

        assert await self._is_logged(world, above, caplog)

    async def test_a_cosine_equal_to_the_threshold_is_a_near_duplicate(
        self,
        world: World,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        threshold = _as_32_bit(settings.DUPLICATE_SIMILARITY_THRESHOLD)
        monkeypatch.setattr(settings, "DUPLICATE_SIMILARITY_THRESHOLD", threshold)
        _, at = steps_around(threshold)

        assert float(at) == threshold
        assert await self._is_logged(world, at, caplog)


async def _event(world: World, number: int, vector: vectors.Vector) -> Event:
    item = make_item("alpha", f"post-{number}", published_at=world.clock.now())
    event = await make_event(world, f"evt-{number:032x}", [item])
    await world.ctx.items.store_embeddings([(item.id, vector)])

    return event


async def _thread_id(world: World, event: Event) -> str | None:
    found = await world.ctx.events.find_by_id(event.id)
    assert not is_error(found)

    return found.thread_id


async def _joins_the_thread(world: World, cosine: numpy.float32) -> bool:
    first = await _event(world, 1, unit(0))
    await threads.link_events(world.ctx, [first.id], zone=UTC)
    second = await _event(world, 2, _planted(cosine))
    await threads.link_events(world.ctx, [second.id], zone=UTC)

    return await _thread_id(world, second) == await _thread_id(world, first)


@pytest.mark.requirement("FR4.1")
class TestThreadThreshold:
    async def test_one_step_under_the_threshold_starts_a_thread(
        self, world: World
    ) -> None:
        below, _ = steps_around(settings.THREAD_SIMILARITY_THRESHOLD)

        assert not await _joins_the_thread(world, below)

    async def test_the_first_step_not_under_the_threshold_joins(
        self, world: World
    ) -> None:
        _, above = steps_around(settings.THREAD_SIMILARITY_THRESHOLD)

        assert await _joins_the_thread(world, above)

    async def test_a_cosine_equal_to_the_threshold_joins(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        threshold = _as_32_bit(settings.THREAD_SIMILARITY_THRESHOLD)
        monkeypatch.setattr(settings, "THREAD_SIMILARITY_THRESHOLD", threshold)
        _, at = steps_around(threshold)

        assert float(at) == threshold
        assert await _joins_the_thread(world, at)

    async def test_of_two_threads_equally_near_the_one_seen_last_is_joined(
        self, world: World
    ) -> None:
        """Both candidates have the same cosine to the last bit, so the choice is
        the rule for ties and not a difference in rounding. No requirement names
        the rule; the test records the one the service has, so that it stays one
        rule."""

        _, above = steps_around(settings.THREAD_SIMILARITY_THRESHOLD)
        earlier = await _event(world, 1, unit(1))
        await threads.link_events(world.ctx, [earlier.id], zone=UTC)
        world.clock.advance(timedelta(hours=1))
        later = await _event(world, 2, unit(2))
        await threads.link_events(world.ctx, [later.id], zone=UTC)
        world.clock.advance(timedelta(hours=1))
        vector = planted_exactly(above, base=1, other=3)
        vector[2] = above
        assert vectors.cosine_similarity(vector, unit(1)) == float(above)
        assert vectors.cosine_similarity(vector, unit(2)) == float(above)
        newest = await _event(world, 3, vector)

        await threads.link_events(world.ctx, [newest.id], zone=UTC)

        assert await _thread_id(world, newest) == await _thread_id(world, later)
        assert await _thread_id(world, newest) != await _thread_id(world, earlier)
