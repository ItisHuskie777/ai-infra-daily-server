"""The clustering stage multiplies the matrix of all vectors by one vector once per
item. On a machine with many cores the linear-algebra library spreads each product
over all of them, which for thousands of small products costs several times the work
(27 s in a timed run where one thread took 4 s). The stage
must hold the library to one thread while it runs and give the limit back after.

The number of threads cannot be seen in the stage's output, so the test reads it
from inside the stage: it notes the library's limit when the stage asks for the
age of the events, which is before the products, and when it stores new ones, after."""

from collections.abc import Sequence
from datetime import datetime

import pytest
import threadpoolctl

from app.models import Event
from app.pipeline import cluster
from app.repositories.events import EventRepository
from tests.fakes.adapters import make_item
from tests.fakes.database import InjectedFault
from tests.fakes.embeddings import unit
from tests.fakes.world import World
from tests.integration.conftest import partition
from tests.integration.conftest import store

_THREADS_OUTSIDE = 4


def _linear_algebra_threads() -> list[int]:
    return [
        int(library["num_threads"])
        for library in threadpoolctl.threadpool_info()
        if library["user_api"] == "blas"
    ]


@pytest.mark.requirement("QA1")
async def test_clustering_holds_the_linear_algebra_library_to_one_thread(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[int] = []
    create = EventRepository.create
    creation_times = EventRepository.creation_times

    async def sampling(self: EventRepository, event: Event) -> None:
        seen.extend(_linear_algebra_threads())
        await create(self, event)

    async def sampling_before(
        self: EventRepository, event_ids: Sequence[str]
    ) -> dict[str, datetime]:
        seen.extend(_linear_algebra_threads())

        return await creation_times(self, event_ids)

    monkeypatch.setattr(EventRepository, "create", sampling)
    monkeypatch.setattr(EventRepository, "creation_times", sampling_before)

    items = [
        make_item("alpha", f"post-{index}", published_at=world.clock.now())
        for index in range(3)
    ]

    await store(world, items, [unit(index) for index in range(3)])

    with threadpoolctl.threadpool_limits(limits=_THREADS_OUTSIDE, user_api="blas"):
        # Without a library to limit, or with a limit it does not take, the test
        # would pass whatever the stage did.
        assert _linear_algebra_threads() == [_THREADS_OUTSIDE]

        await cluster.cluster_recent_items(world.ctx)
        after = _linear_algebra_threads()

    assert len(await partition(world)) == 3
    # Two samples are from before the products, and one is from each new event.
    assert seen == [1] * 5
    assert after == [_THREADS_OUTSIDE]


async def test_the_limit_is_given_back_when_clustering_fails(world: World) -> None:
    item = make_item("alpha", "post", published_at=world.clock.now())
    await store(world, [item], [unit(0)])
    world.database.fail_at(1)

    with threadpoolctl.threadpool_limits(limits=_THREADS_OUTSIDE, user_api="blas"):
        with pytest.raises(InjectedFault):
            await cluster.cluster_recent_items(world.ctx)

        assert _linear_algebra_threads() == [_THREADS_OUTSIDE]
