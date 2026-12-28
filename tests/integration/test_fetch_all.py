"""`fetch_all` must survive any mix of failing sources (FR1.5, QA2). The failures are
injected through scripted adapters: a property draws a failure mode for every source,
so every subset of failing sources is reachable, and checks that the healthy items and
one health record per source always come back. The caps are tested at their
boundaries."""

import asyncio
from datetime import timedelta

import pytest
from hypothesis import example
from hypothesis import given
from hypothesis import strategies as st

from app import settings
from app.models import HackerNewsConfig
from app.models import Language
from app.models import Source
from app.models import SourceCategory
from app.models import SourceHealth
from app.models import SourceItem
from app.sources import fetch_all
from app.sources._common import FetchError
from tests.fakes.adapters import ScriptedAdapter
from tests.fakes.adapters import make_item
from tests.fakes.world import World
from tests.fakes.world import build_world
from tests.integration.conftest import CountingAdapter

_SOURCES = ("s0", "s1", "s2", "s3", "s4")
_MODES = ("ok", "empty", "error", "raise", "timeout", "unsupported")
_ITEMS_PER_HEALTHY_SOURCE = 3


async def _fetch(
    world: World, adapter: ScriptedAdapter | None = None
) -> fetch_all.FetchOutcome:
    chosen = adapter or world.adapter

    return await fetch_all.fetch_all(
        world.ctx,
        await world.ctx.sources.list_enabled(),
        adapters={chosen.kind: chosen},
    )


def _items(world: World, source: str, count: int) -> list[SourceItem]:
    return [
        make_item(
            source,
            f"p{index}",
            published_at=world.clock.now() - timedelta(minutes=index + 1),
        )
        for index in range(count)
    ]


async def _add_unsupported(world: World, source_id: str) -> None:
    await world.ctx.sources.seed(
        [
            Source(
                id=source_id,
                name=f"Source {source_id}",
                category=SourceCategory.COMMUNITY,
                language=Language.EN,
                enabled=True,
                weight=1.0,
                config=HackerNewsConfig(mode="front", min_points=0, comment_limit=0),
            )
        ],
        now=world.clock.now(),
    )


_EXPECTED_ERROR = {
    "ok": None,
    "empty": None,
    "error": "rate_limited",
    "raise": "fetch_failed",
    "timeout": "fetch_failed",
    "unsupported": "unsupported",
}
_EXPECTED_DETAIL = {
    "ok": None,
    "empty": None,
    "error": None,
    "raise": "scripted adapter failure",
    "timeout": "deadline",
    "unsupported": "hn",
}


async def _scenario(modes: tuple[str, ...], deadline: float) -> None:
    world = await build_world(sources=())
    expected: list[SourceItem] = []

    for source, mode in zip(_SOURCES, modes, strict=True):
        if mode == "unsupported":
            await _add_unsupported(world, source)

            continue

        await world.add_source(source)

        if mode == "ok":
            items = _items(world, source, _ITEMS_PER_HEALTHY_SOURCE)
            world.adapter.give(source, items)
            expected.extend(items)
        elif mode == "error":
            world.adapter.fail(source, FetchError.RATE_LIMITED)
        elif mode == "raise":
            world.adapter.explode(source)
        elif mode == "timeout":
            world.adapter.hang(source, deadline * 40)

    outcome = await _fetch(world)

    assert list(outcome.items) == expected

    assert outcome.health == tuple(
        SourceHealth(
            source_id=source,
            name=f"Source {source}",
            ok=mode in {"ok", "empty"},
            error=_EXPECTED_ERROR[mode],
            item_count=_ITEMS_PER_HEALTHY_SOURCE if mode == "ok" else 0,
        )
        for source, mode in zip(_SOURCES, modes, strict=True)
    )

    rows = await world.database.fetch_all(
        "SELECT source_id, ok, error, detail, item_count FROM source_runs "
        "ORDER BY source_id"
    )

    assert rows == [
        {
            "source_id": source,
            "ok": int(mode in {"ok", "empty"}),
            "error": _EXPECTED_ERROR[mode],
            "detail": _EXPECTED_DETAIL[mode],
            "item_count": _ITEMS_PER_HEALTHY_SOURCE if mode == "ok" else 0,
        }
        for source, mode in zip(_SOURCES, modes, strict=True)
    ]

    await world.close()


@pytest.mark.requirement("FR1.5")
@pytest.mark.requirement("QA2")
class TestFailingSources:
    @given(
        modes=st.tuples(*(st.sampled_from(_MODES) for _ in _SOURCES)),
    )
    @example(modes=("error", "raise", "timeout", "unsupported", "error"))
    @example(modes=("ok", "ok", "ok", "ok", "ok"))
    @example(modes=("raise", "ok", "timeout", "ok", "error"))
    def test_every_healthy_item_arrives_whatever_the_others_do(
        self, modes: tuple[str, ...]
    ) -> None:
        deadline = 0.05
        patch = pytest.MonkeyPatch()
        patch.setattr(settings, "SOURCE_DEADLINE_SECONDS", deadline)

        try:
            asyncio.run(_scenario(modes, deadline))
        finally:
            patch.undo()

    async def test_a_slow_source_under_the_deadline_is_healthy(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "SOURCE_DEADLINE_SECONDS", 0.5)
        world.adapter.hang("alpha", 0.01)

        outcome = await _fetch(world)

        assert [health.ok for health in outcome.health] == [True, True, True]

    async def test_cancellation_is_not_swallowed(self, world: World) -> None:
        world.adapter.hang("alpha", 30.0)
        task = asyncio.create_task(_fetch(world))
        await asyncio.sleep(0.01)  # smell: lets the fetch reach the hanging source
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

    async def test_a_cancelled_adapter_cancels_the_fetch(self, world: World) -> None:
        class Cancelling(ScriptedAdapter):
            async def fetch(self, ctx: object, source: Source) -> list[SourceItem]:
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await _fetch(world, Cancelling())

    async def test_health_times_come_from_the_clock(self, world: World) -> None:
        await _fetch(world)

        rows = await world.database.fetch_all(
            "SELECT DISTINCT started_at, finished_at FROM source_runs"
        )

        assert rows == [
            {
                "started_at": "2026-11-02T09:00:00.000000Z",
                "finished_at": "2026-11-02T09:00:00.000000Z",
            }
        ]


@pytest.mark.requirement("FR1.5")
class TestWhichSourcesAreFetched:
    async def test_a_disabled_source_is_not_fetched_and_has_no_health_record(
        self, world: World
    ) -> None:
        disabled = await world.add_source("off", enabled=False)
        world.adapter.give("off", _items(world, "off", 2))
        sources = [*await world.ctx.sources.list_enabled(), disabled]

        outcome = await fetch_all.fetch_all(
            world.ctx, sources, adapters={"rss": world.adapter}
        )

        assert world.adapter.fetched.count("off") == 0
        assert sorted(world.adapter.fetched) == ["alpha", "beta", "gamma"]

        assert [health.source_id for health in outcome.health] == [
            "alpha",
            "beta",
            "gamma",
        ]

        assert outcome.items == ()

    async def test_no_sources_gives_an_empty_outcome(self, world: World) -> None:
        outcome = await fetch_all.fetch_all(
            world.ctx, [], adapters={"rss": world.adapter}
        )

        assert outcome == fetch_all.FetchOutcome(items=(), health=())

    async def test_health_follows_the_order_of_the_sources_given(
        self, world: World
    ) -> None:
        sources = list(reversed(await world.ctx.sources.list_enabled()))

        outcome = await fetch_all.fetch_all(
            world.ctx, sources, adapters={"rss": world.adapter}
        )

        assert [health.source_id for health in outcome.health] == [
            "gamma",
            "beta",
            "alpha",
        ]


class TestCaps:
    @pytest.mark.parametrize(("returned", "kept"), [(39, 39), (40, 40), (41, 40)])
    async def test_a_source_contributes_at_most_40_items(
        self, world: World, returned: int, kept: int
    ) -> None:
        items = _items(world, "alpha", returned)
        # Oldest first, so a cut that kept the first 40 would keep the wrong ones.
        world.adapter.give("alpha", list(reversed(items)))

        outcome = await _fetch(world)

        assert list(outcome.items) == items[:kept]
        assert outcome.health[0].item_count == kept

    async def test_an_item_two_sources_return_is_kept_once_for_the_first(
        self, world: World
    ) -> None:
        shared = _items(world, "alpha", 1)[0]
        own = _items(world, "beta", 2)[1]
        world.adapter.give("alpha", [shared])

        world.adapter.give(
            "beta", [shared.model_copy(update={"source_id": "beta"}), own]
        )

        outcome = await _fetch(world)

        assert list(outcome.items) == [shared, own]
        # Health reports what each source returned, before the duplicate is dropped.
        assert [health.item_count for health in outcome.health] == [1, 2, 0]

    @pytest.mark.parametrize("sources", [8, 9, 20])
    async def test_never_more_than_eight_fetches_at_once(self, sources: int) -> None:
        world = await build_world(sources=[f"s{index:02d}" for index in range(sources)])
        adapter = CountingAdapter()

        outcome = await _fetch(world, adapter)

        assert len(outcome.health) == sources
        assert adapter.peak == min(sources, settings.SOURCE_FETCH_CONCURRENCY) == 8
        await world.close()
