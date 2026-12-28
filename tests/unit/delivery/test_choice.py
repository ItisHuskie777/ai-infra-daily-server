"""Which entries one reader gets."""

import json

import pytest

from app import settings
from app.delivery import build
from app.delivery.select import Entry
from app.delivery.select import History
from app.delivery.select import Taste
from app.delivery.select import choose
from app.delivery.select import is_new
from app.delivery.select import score
from app.models import DigestSection
from app.models import DigestStyle
from app.models import Topic
from app.repositories.recipients import Recipient
from app.repositories.recipients import SourceChoice

_SECTION = DigestSection.MODELS
_TASTE = Taste(
    style=DigestStyle.BRIEF,
    topic_weights={},
    liked_words=(),
    avoided_words=(),
    muted_sources=frozenset(),
    source_weights={},
)
_PLAIN = Entry(
    event_id="event",
    summary_signature="s",
    section=_SECTION,
    topics=(),
    relevance=0.5,
    factor=1.0,
    sources=(("lab", 1.0), ("paper", 0.8)),
    lead_source_id="lab",
    keywords_text="a serving stack for gpus",
    title_key="",
    item_ids=frozenset({"one", "two"}),
    report_ids=frozenset({"one"}),
    has_voice=False,
    is_community_only=False,
)


def _taste(**changes: object) -> Taste:
    fields = {name: getattr(_TASTE, name) for name in Taste.__slots__}

    return Taste(**{**fields, **changes})  # type: ignore[arg-type]


def _many(count: int, **changes: object) -> list[Entry]:
    """In falling order of relevance, each led by a source of its own."""

    return [
        _PLAIN._replace(
            event_id=f"event-{index:02}",
            relevance=0.9 - index * 0.01,
            lead_source_id=f"source-{index}",
            title_key=f"title-{index}",
        )._replace(**changes)
        for index in range(count)
    ]


def _ids(
    entries: list[Entry],
    *,
    taste: Taste = _TASTE,
    history: History = History(),  # noqa: B008
    similar: dict[str, frozenset[str]] | None = None,
    unpublished: frozenset[str] = frozenset(),
) -> list[int]:
    choice = choose(
        entries,
        similar=similar or {},
        unpublished=unpublished,
        taste=taste,
        history=history,
    )

    return [int(entry.event_id[-2:]) for entry, *_ in choice.placements]


class TestScore:
    @pytest.mark.parametrize(
        ("taste", "expected"),
        [
            (_TASTE, 0.5),
            (_taste(muted_sources=frozenset({"lab"})), 0.4),
            (_taste(muted_sources=frozenset({"lab", "paper"})), 0.0),
            (_taste(source_weights={"paper": 2.0}), 0.8),
            (_taste(liked_words=("gpu", "serving", "chess")), 0.8),
            (_taste(avoided_words=("gpu",)), 0.25),
            (_taste(avoided_words=("gpu", "serving", "stack")), 0.0),
        ],
    )
    def test_the_taste_of_the_reader_moves_it(
        self, taste: Taste, expected: float
    ) -> None:
        assert score(_PLAIN, taste) == pytest.approx(expected)

    def test_the_topics_and_the_edition_move_it(self) -> None:
        entry = _PLAIN._replace(topics=(Topic.AGENTS, Topic.POLICY), factor=0.5)
        taste = _taste(topic_weights={Topic.AGENTS: 2.0})

        assert score(entry, taste) == pytest.approx(0.5 * 1.5 * 0.5)


class TestReceived:
    @pytest.mark.parametrize(
        ("history", "expected"),
        [
            (History(), True),
            (History(summaries=frozenset({("event", "s")})), False),
            (History(summaries=frozenset({("event", "old")})), True),
            (History(event_ids=frozenset({"event"})), False),
            (History(title_keys=frozenset({"key"})), False),
            # The report is new.
            (History(item_ids=frozenset({"two"})), True),
            # Only a comment is new.
            (History(item_ids=frozenset({"one"})), False),
            (History(item_ids=frozenset({"one", "two"})), False),
        ],
    )
    def test_a_story_comes_back_only_with_news(
        self, history: History, expected: bool
    ) -> None:
        assert is_new(_PLAIN._replace(title_key="key"), history) is expected

    def test_two_new_comments_are_enough(self) -> None:
        entry = _PLAIN._replace(item_ids=frozenset({"one", "two", "three"}))

        assert is_new(entry, History(item_ids=frozenset({"one"})))


class TestChoose:
    @pytest.mark.parametrize("style", list(DigestStyle))
    def test_the_style_is_the_number_for_each_section(self, style: DigestStyle) -> None:
        entries = [
            *_many(30),
            *(
                entry._replace(
                    event_id=f"other-{index:02}", section=DigestSection.OTHER
                )
                for index, entry in enumerate(_many(3))
            ),
        ]

        chosen = _ids(entries, taste=_taste(style=style))

        assert len(chosen) == settings.DIGEST_EVENTS_PER_CATEGORY[style] + 3

    def test_the_lead_is_the_best_entry_of_all_sections(self) -> None:
        low = _PLAIN._replace(event_id="low", relevance=0.3)

        high = _PLAIN._replace(
            event_id="high", relevance=0.8, section=list(DigestSection)[-1]
        )

        choice = choose(
            [low, high],
            similar={},
            unpublished=frozenset(),
            taste=_TASTE,
            history=History(),
        )

        assert [entry.event_id for entry, *_ in choice.placements] == ["low", "high"]
        assert choice.lead == high

    def test_one_story_told_twice_is_kept_once(self) -> None:
        similar = {"event-00": frozenset({"event-01"}), "event-01": frozenset()}

        assert _ids(_many(3), similar=similar) == [0, 2]

    def test_an_entry_that_was_taken_out_is_not_chosen(self) -> None:
        assert _ids(_many(3), unpublished=frozenset({"event-01"})) == [0, 2]

    def test_what_scores_next_to_nothing_is_left_out(self) -> None:
        assert _ids(_many(2, relevance=0.04)) == []

    def test_one_source_leads_two_before_the_others(self) -> None:
        entries = _many(12)
        entries[:4] = [entry._replace(lead_source_id="lab") for entry in entries[:4]]

        assert _ids(entries) == [0, 1, 4, 5, 6, 7, 8, 9, 10, 11]

    def test_forums_fill_only_what_is_left_beyond_their_three(self) -> None:
        entries = [
            *_many(6, is_community_only=True),
            *(
                entry._replace(event_id=f"event-{index + 6:02}", relevance=0.2)
                for index, entry in enumerate(_many(6))
            ),
        ]

        assert _ids(entries)[:4] == [0, 1, 2, 6]
        assert len(_ids(entries)) == 10

    def test_individual_voices_get_their_share(self) -> None:
        entries = [
            entry._replace(has_voice=index in {0, 11, 12, 13})
            for index, entry in enumerate(_many(15))
        ]

        assert _ids(entries) == [0, 1, 2, 3, 4, 5, 6, 7, 11, 12]


class TestTaste:
    def test_it_is_read_from_what_the_accounts_store(self) -> None:
        reader = Recipient(
            id="ann",
            email="ann@example.org",
            digest_style="deep",
            interests_json=json.dumps(
                {
                    "topics": ["Serving "],
                    "topic_weights": {"agents": 1.5, "gone": 9},
                    "keywords_include": ["GPU", "", "gpu"],
                    "keywords_exclude": ["Crypto"],
                    "blocked_sources": ["forum"],
                    "a_later_field": {"x": 1},
                }
            ),
            is_canary=False,
            sources=(
                SourceChoice(source_id="lab", weight=1.3, muted=False),
                SourceChoice(source_id="paper", weight=1.0, muted=True),
            ),
        )

        taste = build.taste_of(reader)

        assert taste == Taste(
            style=DigestStyle.DEEP,
            topic_weights={Topic.AGENTS: 1.5},
            liked_words=("serving", "gpu"),
            avoided_words=("crypto",),
            muted_sources=frozenset({"paper", "forum"}),
            source_weights={"lab": 1.3, "paper": 1.0},
        )
