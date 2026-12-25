"""FR5.2 and FR5.6 on the digest that is stored and sent.

The unit tests check `select_for_digest` and `trim_to_budget` one call at a time. The
two defects found there were in how the calls follow each other inside a run: the
selection met the voice share on budget plus spare and kept the pinned story, and the
cut to the budget then removed both. These tests read the sections of a real digest."""

import re
from datetime import timedelta

import pytest

from app import settings
from app.models import DigestStyle
from app.models import ItemKind
from app.models import RunStatus
from app.models import SourceCategory
from app.pipeline import threads
from app.repositories import DigestPlacementRecord
from tests.fakes.llm import PLAN
from tests.fakes.llm import SCORE_SHEET
from tests.fakes.llm import Reply
from tests.fakes.world import World

pytestmark = [pytest.mark.requirement("FR5.2"), pytest.mark.requirement("FR5.6")]

_BUDGET = settings.DIGEST_EVENTS_PER_CATEGORY[DigestStyle.BALANCED]
_EVENT = re.compile(r"^Event (evt-[0-9a-f]+): <untrusted>(.*?)</untrusted>", re.M)


def _score_by_title(user: str) -> Reply:
    """Reports score 0.9, commentary 0.5 and the pinned story 0.1, all on one topic,
    so they compete for the places of one category."""

    scores = []

    for event_id, title in _EVENT.findall(user):
        relevance = 0.9

        if "commentary" in title:
            relevance = 0.5
        elif "pinned" in title:
            relevance = 0.1

        scores.append(
            {
                "event_id": event_id,
                "relevance": relevance,
                "rationale": "scripted",
                "topics": ["models"],
            }
        )

    return {"scores": scores}


async def _a_busy_day(world: World, *, reports: int, voices: int) -> None:
    """Every story from its own source, so the limit of two events per source in a
    category plays no part."""

    world.llm.on(SCORE_SHEET, _score_by_title)

    for index in range(reports):
        source = f"paper-{index:02d}"
        await world.add_source(source, category=SourceCategory.MEDIA)
        world.new_items(source, 1)

    for index in range(voices):
        source = f"voice-{index:02d}"
        await world.add_source(source, category=SourceCategory.AUTHOR)
        item = world.new_items(source, 1, kind=ItemKind.COMMENTARY)[0]

        world.adapter.give(
            source, [item.model_copy(update={"title": f"A commentary by {source}"})]
        )


async def _placements(
    world: World, digest_id: str | None
) -> list[DigestPlacementRecord]:
    assert digest_id is not None

    return await world.ctx.digests.list_placements(digest_id)


async def _voice_count(world: World, placements: list[DigestPlacementRecord]) -> int:
    count = 0

    for placement in placements:
        items = await world.ctx.items.find_by_ids(list(placement.item_ids))
        count += any(item.kind is ItemKind.COMMENTARY for item in items)

    return count


async def test_a_full_category_holds_its_budget_and_its_share_of_voices(
    world: World,
) -> None:
    await _a_busy_day(world, reports=25, voices=8)

    outcome = await world.run()

    placements = await _placements(world, outcome.digest_id)
    assert outcome.status is RunStatus.SENT
    assert {placement.section.value for placement in placements} == {"models"}
    assert len(placements) == _BUDGET
    assert await _voice_count(world, placements) >= 5
    assert [placement.position for placement in placements] == list(range(_BUDGET))


async def test_the_share_survives_the_editor_merging_two_stories(world: World) -> None:
    await _a_busy_day(world, reports=25, voices=8)
    world.llm.on(PLAN, lambda _user: {"same_story": [[0, 1]], "repeats": [2]})

    outcome = await world.run()

    placements = await _placements(world, outcome.digest_id)
    assert len(placements) == _BUDGET
    assert await _voice_count(world, placements) >= 5


async def test_a_day_with_few_voices_shows_the_ones_it_has(world: World) -> None:
    await _a_busy_day(world, reports=25, voices=2)

    outcome = await world.run()

    placements = await _placements(world, outcome.digest_id)
    assert len(placements) == _BUDGET
    assert await _voice_count(world, placements) == 2


async def test_a_pinned_story_is_in_the_digest_although_it_ranks_last(
    world: World,
) -> None:
    await world.add_source("followed")
    first = world.new_items("followed", 1, story="pinned-story")[0]

    world.adapter.give(
        "followed", [first.model_copy(update={"title": "The pinned story begins"})]
    )

    await world.run()
    thread = (await world.ctx.threads.list_active(since=world.clock.now()))[0]
    await threads.set_pinned(world.ctx, thread.id, pinned=True)

    world.clock.advance(timedelta(days=1))
    await _a_busy_day(world, reports=25, voices=8)

    world.adapter.give(
        "followed",
        [
            world.new_items("followed", 1, story="pinned-story")[0].model_copy(
                update={"title": "The pinned story goes on"}
            )
        ],
    )

    outcome = await world.run()

    placements = await _placements(world, outcome.digest_id)

    titles = {
        item.title
        for placement in placements
        for item in await world.ctx.items.find_by_ids(list(placement.item_ids))
    }

    assert outcome.status is RunStatus.SENT
    assert "The pinned story goes on" in titles
    assert len(placements) == _BUDGET
