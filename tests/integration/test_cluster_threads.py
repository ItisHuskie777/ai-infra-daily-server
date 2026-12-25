"""The clustering stage multiplies the matrix of all vectors by one vector once per
item. On a machine with many cores the linear-algebra library spreads each product
over all of them, which for thousands of small products costs several times the work
(27 s in the timed runs of `tests/performance` where one thread takes 4 s). The stage
must hold the library to one thread while it runs and give the limit back after.

The number of threads cannot be seen in the stage's output, so the test reads it
from inside the stage: the clock here notes the library's limit whenever the service
asks for the time, which clustering does once at its start and once per new event."""

from datetime import datetime
from typing import override

import pytest
import threadpoolctl

from app.adapters.clock import ImplementsClock
from app.context import Context
from app.pipeline import cluster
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


class _SamplingClock(ImplementsClock):
    __slots__ = ("_inner", "seen")

    def __init__(self, inner: ImplementsClock) -> None:
        self._inner = inner
        self.seen: list[int] = []

    @override
    def now(self) -> datetime:
        self.seen.extend(_linear_algebra_threads())

        return self._inner.now()


@pytest.mark.requirement("QA1")
async def test_clustering_holds_the_linear_algebra_library_to_one_thread(
    world: World,
) -> None:
    clock = _SamplingClock(world.clock)

    ctx = Context(
        http=world.http,
        llm=world.llm,
        embeddings=world.embeddings,
        browser=None,
        email=world.email,
        clock=clock,
        database=world.database,
        ids=world.ids,
        adapters=world.adapters,
    )

    items = [
        make_item("alpha", f"post-{index}", published_at=world.clock.now())
        for index in range(3)
    ]

    await store(world, items, [unit(index) for index in range(3)])

    with threadpoolctl.threadpool_limits(limits=_THREADS_OUTSIDE, user_api="blas"):
        # Without a library to limit, or with a limit it does not take, the test
        # would pass whatever the stage did.
        assert _linear_algebra_threads() == [_THREADS_OUTSIDE]

        await cluster.cluster_recent_items(ctx)
        after = _linear_algebra_threads()

    assert len(await partition(world)) == 3
    assert len(clock.seen) >= 4
    assert set(clock.seen) == {1}
    assert after == [_THREADS_OUTSIDE]


async def test_the_limit_is_given_back_when_clustering_fails(world: World) -> None:
    item = make_item("alpha", "post", published_at=world.clock.now())
    await store(world, [item], [unit(0)])
    world.database.fail_at(1)

    with threadpoolctl.threadpool_limits(limits=_THREADS_OUTSIDE, user_api="blas"):
        with pytest.raises(InjectedFault):
            await cluster.cluster_recent_items(world.ctx)

        assert _linear_algebra_threads() == [_THREADS_OUTSIDE]
