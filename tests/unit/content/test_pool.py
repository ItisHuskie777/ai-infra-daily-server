import pytest

from app import settings
from app.content import pool
from app.models import RankedEvent
from app.models import Topic
from tests.unit.pipeline.builders import ranked_event
from tests.unit.pipeline.builders import stored_item


@pytest.fixture(autouse=True)
def small_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POOL_MAX_EVENTS", 10)
    monkeypatch.setattr(settings, "POOL_KEYWORD_SLOTS", 3)
    monkeypatch.setattr(settings, "POOL_TOPIC_FLOOR", 1)


def _events(
    prefix: str,
    count: int,
    *,
    score: float,
    topic: Topic = Topic.MODELS,
    title: str = "An ordinary report",
) -> list[RankedEvent]:
    return [
        ranked_event(
            f"{prefix}{number}",
            [stored_item(f"{prefix}{number}", title=title)],
            score=score - number / 1000,
            topics=(topic,),
        )
        for number in range(count)
    ]


def _ids(built: pool.Pool) -> list[str]:
    return [entry.event.id for entry in built.entries]


def test_matches_of_a_keyword_enter_however_low_they_score() -> None:
    events = [
        *_events("big", 20, score=0.9),
        *_events("niche", 1, score=0.0, title="A Quokka study"),
    ]

    assert "evt-niche0" not in _ids(pool.build(events, []))

    built = pool.build(events, ["quokka"])

    assert "evt-niche0" in _ids(built)
    assert built.keywords_not_admitted == 0
    assert len(built.entries) == 10


def test_keywords_share_their_places_and_the_rest_are_counted() -> None:
    events = [
        *_events("big", 20, score=0.9),
        *_events("a", 5, score=0.01, title="An alpaca"),
        *_events("b", 5, score=0.01, title="A bobcat"),
        *_events("c", 5, score=0.01, title="A caracal"),
        *_events("d", 5, score=0.01, title="A dugong"),
    ]

    built = pool.build(events, ["alpaca", "bobcat", "caracal", "dugong", "nowhere"])

    admitted = {id_ for id_ in _ids(built) if not id_.startswith("evt-big")}
    assert admitted == {"evt-a0", "evt-b0", "evt-c0"}
    # `nowhere` matches no event, so nothing was kept out for it.
    assert built.keywords_not_admitted == 1


def test_a_topic_far_below_the_others_has_its_floor() -> None:
    events = [
        *_events("big", 20, score=0.9),
        *_events("law", 3, score=0.1, topic=Topic.POLICY),
    ]

    assert "evt-law0" in _ids(pool.build(events, []))


def test_an_event_below_the_least_score_is_left_out_without_a_keyword() -> None:
    low = _events("low", 1, score=settings.MIN_RECOMMENDATION_SCORE - 0.01)

    assert pool.build(low, []).entries == ()


def test_the_entries_are_best_first() -> None:
    events = [
        *_events("a", 3, score=0.9),
        *_events("b", 3, score=0.5, topic=Topic.POLICY),
    ]

    assert _ids(pool.build(events, [])) == [event.id for event in events]


def test_delivery_finds_a_keyword_that_the_pool_matched_at_the_end_of_the_text() -> (
    None
):
    event = ranked_event("long", [stored_item("long", title="word " * 200)])
    matched = pool.match_text(event, event.topics)

    text = pool.keywords_text("H" * 500, event, event.topics)

    assert matched in text
    assert len(text) <= 600


def test_a_source_that_floods_its_feed_leaves_room_for_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "POOL_EVENTS_PER_SOURCE", 4)

    flood = [
        ranked_event(
            f"flood{number}",
            [
                stored_item(
                    f"flood{number}", source_id="flood", title="A quokka, a quoll"
                )
            ],
            score=0.95,
        )
        for number in range(30)
    ]

    shared = ranked_event(
        "shared",
        [stored_item("x", source_id="flood"), stored_item("y", source_id="lab")],
        score=0.5,
    )

    events = [*flood, shared, *_other_sources(5)]

    ids = _ids(pool.build(events, ["quokka", "quoll"]))

    assert sum("flood" in id_ for id_ in ids) == 4
    assert len(ids) == 10


def _other_sources(count: int) -> list[RankedEvent]:
    return [
        ranked_event(
            f"other{number}",
            [stored_item(f"other{number}", source_id=f"other-{number}")],
            score=0.4,
        )
        for number in range(count)
    ]


def test_a_keyword_is_found_at_the_beginning_of_a_word() -> None:
    events = [
        *_events("big", 20, score=0.9),
        *_events("in", 1, score=0.0, title="Cloud storage"),
        *_events("word", 1, score=0.0, title="Better RAG, faster"),
    ]

    ids = _ids(pool.build(events, ["rag"]))

    assert "evt-word0" in ids
    assert "evt-in0" not in ids
