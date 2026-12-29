from datetime import timedelta

from app.adapters.database import ImplementsDatabase
from app.models import ItemKind
from app.models import Language
from app.models import Topic
from app.repositories.editions import EditionRepository
from app.repositories.event_summaries import EventSummaryRepository
from app.repositories.event_summaries import StoredSummary
from app.repositories.event_summaries import SummaryPayload
from app.repositories.event_summaries import SummaryTake
from app.repositories.pool_keywords import PoolKeywordRepository
from tests.unit.pipeline.builders import NOON


def _summary(
    signature: str, *, headline: str = "First", hours: int = 0
) -> StoredSummary:
    return StoredSummary(
        event_id="evt-a",
        signature=signature,
        headline=headline,
        summary="Text.",
        language=Language.ZH,
        payload=SummaryPayload(
            url="https://alpha.example.org/a",
            takes=(
                SummaryTake(
                    quote="Q",
                    language=Language.EN,
                    author="A",
                    url="https://alpha.example.org/q",
                    stance="for",
                ),
            ),
        ),
        item_ids=("i1", "i2"),
        item_kinds={"i1": ItemKind.MEDIA, "i2": ItemKind.DISCUSSION},
        topics=(Topic.POLICY, Topic.MODELS),
        title_key="first",
        created_at=NOON + timedelta(hours=hours),
    )


async def _event(store: ImplementsDatabase) -> None:
    await store.execute(
        "INSERT INTO events (id, title, created_at, updated_at) "
        "VALUES ('evt-a', 'E', app_now(), app_now())"
    )


async def test_a_summary_comes_back_as_it_was_stored_newest_first(
    store: ImplementsDatabase,
) -> None:
    await _event(store)
    summaries = EventSummaryRepository(store)
    older, newer = _summary("s1"), _summary("s2", hours=1)
    await summaries.save(older)
    await summaries.save(newer)

    assert await summaries.list_for(["evt-a", "evt-b"]) == {"evt-a": [newer, older]}


async def test_a_second_text_for_the_same_items_does_not_replace_the_first(
    store: ImplementsDatabase,
) -> None:
    await _event(store)
    summaries = EventSummaryRepository(store)
    await summaries.save(_summary("s1"))
    await summaries.save(_summary("s1", headline="Second"))

    assert await summaries.list_for(["evt-a"]) == {"evt-a": [_summary("s1")]}


async def test_the_most_common_keywords_come_first(store: ImplementsDatabase) -> None:
    for keyword, users in (("b", 5), ("a", 5), ("c", 9)):
        await store.execute(
            "INSERT INTO pool_keywords (keyword, users) VALUES (?, ?)", (keyword, users)
        )

    keywords = PoolKeywordRepository(store)

    assert await keywords.most_common(limit=2) == ["c", "a"]


async def test_the_sizes_are_those_of_the_window_refused_editions_too(
    store: ImplementsDatabase,
) -> None:
    now = await store.now()

    for name, state, count, age in (
        ("e1", "published", 30, 1),
        ("e2", "held", 40, 1),
        ("e3", "gated", 3, 1),
        ("e4", "revoked", 50, 1),
        ("e5", "published", 99, 3),
    ):
        await store.execute(
            "INSERT INTO editions (id, run_id, state, created_at, entry_count, "
            "stats_json) VALUES (?, 'r', ?, app_now_plus(?), ?, ?)",
            (name, state, -age * 86_400, count, f'{{"items":{count * 2},"x":1}}'),
        )

    sizes = await EditionRepository(store).sizes_since(now - timedelta(days=2))

    assert sorted((size.entries, size.items) for size in sizes) == [
        (3, 6),
        (30, 60),
        (40, 80),
    ]
