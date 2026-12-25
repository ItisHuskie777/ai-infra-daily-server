"""Three things a whole run must do that no earlier system test showed.

Written after mutation analysis of `pipeline/run.py`: mutants that looked for sent
headlines in the future instead of the past, that passed no context to the originals
stage, and that added the stage start to the clock reading instead of subtracting it,
all survived the system tests."""

import time
from datetime import timedelta

import pytest

from app import settings
from app.models import Language
from app.models import RunStatus
from tests.fakes.adapters import make_item
from tests.fakes.world import World
from tests.instrumentation import logs
from tests.system.conftest import sent_items


@pytest.mark.requirement("FR2.2")
async def test_a_headline_sent_yesterday_is_not_sent_again_under_a_new_address(
    world: World,
) -> None:
    headline = "Vendor ships the third version of its model"
    now = world.clock.now()

    world.adapter.give(
        "alpha",
        [make_item("alpha", "original", story="s1", title=headline, published_at=now)],
    )

    first = await world.run()

    world.clock.advance(timedelta(days=1))
    later = world.clock.now()

    reposted = make_item(
        "beta", "repost", story="another", title=headline, published_at=later
    )

    world.adapter.give("beta", [reposted])
    world.new_items("gamma", 1)
    second = await world.run()

    assert (first.status, second.status) == (RunStatus.SENT, RunStatus.SENT)
    assert reposted.id not in {item_id for _digest, item_id in await sent_items(world)}


@pytest.mark.requirement("FR1.5")
async def test_a_story_with_only_chinese_coverage_goes_through_the_originals_stage(
    world: World,
) -> None:
    """The stage tries to fetch the article; the fake network refuses, the story stays
    as it is and the digest goes out."""

    await world.add_source("zh-media", language=Language.ZH)

    article = make_item(
        "zh-media",
        "report",
        story="zh-story",
        title="阿里巴巴发布新一代通义千问大模型",
        text="阿里巴巴今天发布了新一代通义千问大模型。性能在多个基准测试中有所提升。"
        * 6,
        published_at=world.clock.now(),
    )

    world.adapter.give("zh-media", [article])

    outcome = await world.run()

    assert article.language is Language.ZH
    assert outcome.status is RunStatus.SENT
    assert article.url in world.http.gets
    assert article.id in {item_id for _digest, item_id in await sent_items(world)}


@pytest.mark.requirement("QA1")
async def test_the_stage_times_add_up_to_no_more_than_the_run_took(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="app.pipeline.run")
    world.new_items("alpha", 3)

    started = time.perf_counter()
    await world.run()
    elapsed = time.perf_counter() - started

    seconds = [
        float(str(logs.field(record, "seconds")))
        for record in logs.records(caplog, "Stage finished.")
    ]

    assert len(seconds) == 13
    assert all(0.0 <= value <= elapsed for value in seconds)
    assert sum(seconds) <= elapsed


@pytest.mark.requirement("FR1.5")
@pytest.mark.requirement("FR7.1")
async def test_a_feed_longer_than_the_cap_still_brings_its_newest_entries(
    world: World,
) -> None:
    """The service keeps the 40 newest entries of a source. With the clock standing
    still every entry has the same publication time, and the order of the feed decides.
    The nightly state machine found this on 2026-12-05: its feed listed new entries
    last, so the third forced run of a long day had nothing new to send."""

    outcomes = []
    newest: set[str] = set()

    for _ in range(settings.MAX_ITEMS_PER_SOURCE // 2 + 1):
        newest = {item.id for item in world.new_items("alpha", 2)}
        outcomes.append(await world.run(force=True))

    assert {outcome.status for outcome in outcomes} == {RunStatus.SENT}
    assert newest <= {item_id for _digest, item_id in await sent_items(world)}
