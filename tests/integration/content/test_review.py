"""The review of the pool: one question for one set of entries, however often the run
starts."""

import pytest

from app.adapters.llm import LlmError
from app.content import review
from app.content.turns import NOTHING_JUDGED
from app.models import DigestEventPlacement
from app.models import SourceItem
from tests.fakes import llm as fake_llm
from tests.fakes import rows
from tests.fakes.content_world import ContentWorld
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import unit
from tests.unit.pipeline.builders import placement
from tests.unit.pipeline.builders import ranked_event
from tests.unit.pipeline.builders import stored_item


def _entry(name: str, *items: str, score: float = 0.5) -> DigestEventPlacement:
    members = [stored_item(item) for item in items or (f"{name}-item",)]

    return placement(ranked_event(name, members, score=score))


def _names(placements: list[DigestEventPlacement]) -> list[str]:
    return [entry.event.id for entry in placements]


def _questions(content: ContentWorld) -> int:
    return len(content.llm.calls_for(fake_llm.GROUPS))


POOL = [_entry("a", score=0.9), _entry("b", score=0.8), _entry("c", score=0.7)]


@pytest.fixture(autouse=True)
async def vectors(content: ContentWorld) -> None:
    """The first two entries tell one story, and the third another."""

    items = [entry.event.items[0] for entry in POOL]

    await content.ctx.items.insert_new(
        [
            SourceItem(**item.model_dump(include=set(SourceItem.model_fields)))
            for item in items
        ],
        first_seen_at=content.clock.now(),
    )

    for entry in POOL:
        await rows.add(
            content.database,
            "events",
            id=entry.event.id,
            centroid_item_id=entry.event.centroid_item_id,
        )

    await content.ctx.items.store_embeddings(
        list(
            zip(
                [item.id for item in items],
                [unit(0), planted(0.7), unit(2)],
                strict=True,
            )
        )
    )


async def test_a_stored_answer_does_not_get_around_the_check(
    content: ContentWorld,
) -> None:
    """The model puts all three together, in this run and out of the store."""

    content.llm.on(fake_llm.GROUPS, fake_llm.always({"same_story": [[0, 1, 2]]}))

    first = await review.merge_same_story(content.ctx, POOL, NOTHING_JUDGED)
    again = await review.merge_same_story(content.ctx, POOL, NOTHING_JUDGED)

    stored = await content.ctx.reviews.latest()
    assert stored is not None
    assert stored.same_story == (("evt-a", "evt-b", "evt-c"),)
    assert _names(first) == _names(again) == ["evt-a", "evt-c"]
    assert _questions(content) == 1


async def test_an_unchanged_pool_is_reviewed_once_and_merged_every_time(
    content: ContentWorld,
) -> None:
    content.llm.on(fake_llm.GROUPS, fake_llm.always({"same_story": [[0, 1]]}))

    first = await review.merge_same_story(content.ctx, POOL, NOTHING_JUDGED)
    again = await review.merge_same_story(content.ctx, POOL, NOTHING_JUDGED)

    assert _names(first) == ["evt-a", "evt-c"]
    assert again == first
    assert _questions(content) == 1


async def test_the_answer_belongs_to_the_events_and_not_to_their_places(
    content: ContentWorld,
) -> None:
    """New scores put the same entries in another order."""

    content.llm.on(fake_llm.GROUPS, fake_llm.always({"same_story": [[0, 1]]}))
    await review.merge_same_story(content.ctx, POOL, NOTHING_JUDGED)

    merged = await review.merge_same_story(
        content.ctx, [POOL[2], POOL[1], POOL[0]], NOTHING_JUDGED
    )

    assert _names(merged) == ["evt-c", "evt-a"]
    assert _questions(content) == 1


@pytest.mark.parametrize(
    "changed",
    [
        POOL[:2],
        [*POOL, _entry("d")],
        [_entry("a", "a-item", "one-more"), *POOL[1:]],
    ],
    ids=["an entry left", "an entry came", "an entry has a new item"],
)
async def test_a_changed_pool_is_reviewed_again(
    content: ContentWorld, changed: list[DigestEventPlacement]
) -> None:
    await review.merge_same_story(content.ctx, POOL, NOTHING_JUDGED)

    await review.merge_same_story(content.ctx, changed, NOTHING_JUDGED)
    await review.merge_same_story(content.ctx, changed, NOTHING_JUDGED)

    assert _questions(content) == 2


async def test_a_failed_review_changes_nothing_and_is_asked_again(
    content: ContentWorld,
) -> None:
    content.llm.fail(fake_llm.GROUPS, LlmError.NETWORK)

    assert await review.merge_same_story(content.ctx, POOL, NOTHING_JUDGED) == POOL

    content.llm.on(fake_llm.GROUPS, fake_llm.always({"same_story": [[0, 1]]}))
    merged = await review.merge_same_story(content.ctx, POOL, NOTHING_JUDGED)

    assert _names(merged) == ["evt-a", "evt-c"]


async def test_fewer_than_two_entries_are_not_sent_to_the_model(
    content: ContentWorld,
) -> None:
    assert (
        await review.merge_same_story(content.ctx, POOL[:1], NOTHING_JUDGED) == POOL[:1]
    )

    assert _questions(content) == 0
