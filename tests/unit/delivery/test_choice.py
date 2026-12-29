"""Which entries one reader gets."""

import json
from collections import Counter

import pytest

from app import settings
from app.delivery import build
from app.delivery.select import Choice
from app.delivery.select import Entry
from app.delivery.select import History
from app.delivery.select import Placement
from app.delivery.select import Taste
from app.delivery.select import choose
from app.delivery.select import is_new
from app.delivery.select import score
from app.models import DigestSection
from app.models import DigestStyle
from app.models import StoryTier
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
    keywords_text=" a serving stack for gpus ",
    title_key="",
    item_ids=frozenset({"one", "two"}),
    report_ids=frozenset({"one"}),
    has_voice=False,
    is_community_only=False,
)


_POLICY = (Topic.POLICY,)
_TOPIC_OF = {
    DigestSection.MODELS: Topic.MODELS,
    DigestSection.RESEARCH: Topic.RESEARCH,
    DigestSection.INFRASTRUCTURE: Topic.HARDWARE,
    DigestSection.AGENTS: Topic.AGENTS,
    DigestSection.BUSINESS: Topic.BUSINESS,
    DigestSection.POLICY: Topic.POLICY,
    DigestSection.OTHER: Topic.PRODUCTS,
}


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
    def test_one_click_on_less_does_not_count_twice(self) -> None:
        """It lowers the source and the topic. The lower weight decides, and both
        together turn away no more than it."""

        entry = _PLAIN._replace(topics=(Topic.AGENTS,), relevance=0.4)
        sources = {source_id: 0.8 for source_id, _ in _PLAIN.sources}

        both = _taste(source_weights=sources, topic_weights={Topic.AGENTS: 0.8})
        too_low = _taste(source_weights=dict.fromkeys(sources, 0.7))

        assert score(entry, both) > 0
        assert score(entry, too_low) == 0

    @pytest.mark.parametrize(
        ("taste", "expected"),
        [
            (_TASTE, 0.5),
            (_taste(muted_sources=frozenset({"lab"})), 0.4),
            (_taste(muted_sources=frozenset({"lab", "paper"})), 0.0),
            (_taste(source_weights={"paper": 2.0}), 0.8),
            (_taste(liked_words=("GPU", "serving stack", "chess")), 0.8),
            (_taste(avoided_words=("gpu",)), 0.0),
            # The middle of a word is another word.
            (_taste(avoided_words=("tack", "ing")), 0.5),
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

    def test_a_topic_turned_down_moves_it_down(self) -> None:
        entry = _PLAIN._replace(topics=(Topic.POLICY,), relevance=0.8)

        assert score(entry, _taste(topic_weights={Topic.POLICY: 0.5})) == (
            pytest.approx(0.4)
        )


class TestReceived:
    @pytest.mark.parametrize(
        ("history", "expected"),
        [
            (History(), True),
            (History(summaries=frozenset({("event", "s")})), False),
            (History(summaries=frozenset({("event", "old")})), True),
            (History(event_ids=frozenset({"event"})), False),
            (History(title_keys={"key": frozenset({"another"})}), False),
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

    @pytest.mark.parametrize(
        ("told_under_it", "expected"), [({"old"}, True), ({"old", "turn"}, False)]
    )
    def test_the_next_turn_may_have_the_headline_of_the_story_it_continues(
        self, told_under_it: set[str], expected: bool
    ) -> None:
        """Not that of any other story the reader had, such as the turn itself."""

        entry = _PLAIN._replace(title_key="key", continues=frozenset({"old"}))
        history = History(title_keys={"key": frozenset(told_under_it)})

        assert is_new(entry, history) is expected

    def test_two_new_comments_are_enough(self) -> None:
        entry = _PLAIN._replace(item_ids=frozenset({"one", "two", "three"}))

        assert is_new(entry, History(item_ids=frozenset({"one"})))


_BALANCED = _taste(style=DigestStyle.BALANCED)


def _placed(
    entries: list[Entry], *, taste: Taste = _BALANCED
) -> tuple[list[Placement], list[Placement]]:
    """The top stories and the brief ones."""

    choice = choose(
        entries, similar={}, unpublished=frozenset(), taste=taste, history=History()
    )

    top = [p for p in choice.placements if p.tier is StoryTier.TOP]

    return top, [p for p in choice.placements if p.tier is StoryTier.BRIEF]


def _day(per_section: int = 30) -> list[Entry]:
    """An ordinary day: as many stories in each section, in falling order of score over
    all of them, each led by a source of its own."""

    sections = list(DigestSection)
    count = per_section * len(sections)

    return [
        entry._replace(
            event_id=f"event-{index:03}",
            section=sections[index % len(sections)],
            topics=(_TOPIC_OF[sections[index % len(sections)]],),
            relevance=0.95 - 0.6 * index / count,
        )
        for index, entry in enumerate(_many(count))
    ]


class TestTiers:
    @pytest.mark.parametrize(
        ("style", "top", "brief"),
        [
            (DigestStyle.BRIEF, 5, 10),
            (DigestStyle.BALANCED, 8, 20),
            (DigestStyle.DEEP, 12, 58),
        ],
    )
    def test_the_style_is_the_number_of_stories(
        self, style: DigestStyle, top: int, brief: int
    ) -> None:
        first, second = _placed(_day(), taste=_taste(style=style))

        assert (len(first), len(second)) == (top, brief)

    def test_the_long_digest_has_ten_of_each_section_where_there_are_ten(self) -> None:
        entries = [
            entry
            for entry in _day()
            if entry.section is not DigestSection.POLICY or entry.relevance > 0.9
        ]

        top, brief = _placed(entries, taste=_taste(style=DigestStyle.DEEP))

        counts = Counter(p.entry.section for p in (*top, *brief))
        in_policy = sum(entry.section is DigestSection.POLICY for entry in entries)
        assert 0 < in_policy < 10
        assert counts.pop(DigestSection.POLICY) == in_policy
        assert set(counts.values()) == {10}

    def test_the_top_runs_by_score_and_the_rest_by_section(self) -> None:
        top, brief = _placed(_day())

        scores = [p.entry.relevance for p in top]
        places = [list(DigestSection).index(p.entry.section) for p in brief]
        assert scores == sorted(scores, reverse=True)
        assert places == sorted(places)
        assert [p.position for p in (*top, *brief)] == list(range(28))
        assert min(scores) >= max(p.entry.relevance for p in brief)

    def test_the_weakest_brief_story_has_the_last_rank(self) -> None:
        top, brief = _placed(_day()[:26])

        by_rank = sorted((*top, *brief), key=lambda p: p.rank)
        scores = [p.entry.relevance for p in by_rank]
        assert [p.rank for p in by_rank] == list(range(26))
        assert [p.rank for p in top] == [p.position for p in top]
        assert scores == sorted(scores, reverse=True)
        # The last story of the mail is another one.
        assert by_rank[-1] != brief[-1]

    def test_the_lead_is_the_best_entry_of_all_sections(self) -> None:
        entries = _day()

        choice = choose(
            entries,
            similar={},
            unpublished=frozenset(),
            taste=_TASTE,
            history=History(),
        )

        assert choice.lead == entries[0]
        assert choice.placements[0].entry == entries[0]

    def test_an_edition_without_news_for_the_reader_gives_nothing(self) -> None:
        choice = choose(
            _many(3, relevance=0.1),
            similar={},
            unpublished=frozenset(),
            taste=_TASTE,
            history=History(),
        )

        assert choice == Choice(placements=(), lead=None)


class TestFloor:
    @pytest.mark.parametrize("has_voice", [False, True])
    def test_what_is_no_news_is_left_out_on_a_quiet_day_too(
        self, has_voice: bool
    ) -> None:
        entries = _many(3, relevance=0.29, has_voice=has_voice)

        assert _ids(entries) == []
        assert _ids(_many(3, relevance=0.3, has_voice=has_voice)) == [0, 1, 2]

    def test_a_weight_does_not_bring_in_what_is_no_news(self) -> None:
        much_more = _taste(topic_weights=dict.fromkeys(Topic, 1.6))

        assert _ids(_many(2, relevance=0.25, topics=_POLICY), taste=much_more) == []

    def test_a_word_of_the_reader_does(self) -> None:
        asked_for = _taste(liked_words=("gpu",))

        assert _ids(_many(2, relevance=0.05), taste=asked_for) == [0, 1]


class TestTopicWeights:
    def test_hardly_any_leaves_only_what_matters_much(self) -> None:
        taste = _taste(style=DigestStyle.BALANCED, topic_weights={Topic.POLICY: 0.4})

        def of_policy(taste: Taste) -> list[float]:
            top, brief = _placed(_day(), taste=taste)

            return [
                p.entry.relevance
                for p in (*top, *brief)
                if p.entry.section is DigestSection.POLICY
            ]

        assert len(of_policy(_BALANCED)) == 4
        assert of_policy(taste) == []

    def test_much_more_gives_the_section_more_room(self) -> None:
        taste = _taste(style=DigestStyle.BALANCED, topic_weights={Topic.POLICY: 1.6})

        top, brief = _placed(_day(), taste=taste)

        counts = Counter(p.entry.section for p in (*top, *brief))
        assert counts[DigestSection.POLICY] > 28 * settings.DIGEST_SECTION_SHARE + 1

    def test_all_topics_turned_down_are_all_alike(self) -> None:
        taste = _taste(
            style=DigestStyle.BALANCED, topic_weights=dict.fromkeys(Topic, 0.4)
        )

        assert _placed(_day(), taste=taste) == _placed(_day())


class TestChoose:
    def test_one_story_told_twice_is_kept_once(self) -> None:
        similar = {"event-00": frozenset({"event-01"}), "event-01": frozenset()}

        assert _ids(_many(3), similar=similar) == [0, 2]

    @pytest.mark.parametrize("has_all_pairs", [True, False])
    def test_the_latest_turn_takes_the_place_that_the_story_earned(
        self, *, has_all_pairs: bool
    ) -> None:
        """By its own score the third turn would not be in the digest."""

        entries = _many(40)
        first, second, third = entries[0], entries[1], entries[39]
        entries[1] = second._replace(continues=frozenset({first.event_id}))

        entries[39] = third._replace(
            continues=frozenset(
                {second.event_id, *([first.event_id] if has_all_pairs else [])}
            )
        )

        similar = {
            first.event_id: frozenset(
                {second.event_id, *([third.event_id] if has_all_pairs else [])}
            ),
            second.event_id: frozenset({first.event_id, third.event_id}),
            third.event_id: frozenset(
                {second.event_id, *([first.event_id] if has_all_pairs else [])}
            ),
        }

        chosen = _ids(entries, similar=similar)

        assert chosen[0] == 39
        assert not {0, 1} & set(chosen)

    def test_a_turn_that_is_no_news_to_the_reader_does_not_take_the_story_away(
        self,
    ) -> None:
        story, turn = _many(2)

        entries = [
            story,
            turn._replace(relevance=0.1, continues=frozenset({story.event_id})),
        ]

        similar = {
            story.event_id: frozenset({turn.event_id}),
            turn.event_id: frozenset({story.event_id}),
        }

        assert _ids(entries, similar=similar) == [0]

    def test_an_entry_that_was_taken_out_is_not_chosen(self) -> None:
        assert _ids(_many(3), unpublished=frozenset({"event-01"})) == [0, 2]

    def test_a_story_held_back_today_is_not_sent_tomorrow(self) -> None:
        """Two events tell one story. The reader had the better one yesterday."""

        first, second = _many(2)

        twins = [
            first._replace(repeats=frozenset({second.event_id})),
            second._replace(
                repeats=frozenset({first.event_id}),
                item_ids=frozenset({"other"}),
                report_ids=frozenset({"other"}),
            ),
        ]

        yesterday = _ids(twins, similar={first.event_id: frozenset({second.event_id})})

        history = build.history_of(
            [f'[["{first.event_id}","s","models",0,"top"]]'],
            {
                (first.event_id, "s"): build.SummarisedEntry(
                    item_ids=first.item_ids, title_key=first.title_key
                )
            },
        )

        assert yesterday == [0]
        assert _ids(twins, history=history) == []
        # Without the mark the second would be news.
        assert _ids(twins[1:]) == [1]

    def test_one_section_does_not_fill_the_digest(self) -> None:
        entries = [
            *_many(40),
            *(
                entry._replace(
                    event_id=f"event-{index + 40}",
                    relevance=0.35,
                    section=DigestSection.POLICY,
                )
                for index, entry in enumerate(_many(8))
            ),
        ]

        top, brief = _placed(entries, taste=_taste(style=DigestStyle.BALANCED))

        assert sum(p.entry.section is DigestSection.POLICY for p in top) == 3
        assert sum(p.entry.section is DigestSection.POLICY for p in brief) == 5

    def test_one_source_leads_two_top_stories_and_four_in_all(self) -> None:
        entries = _day()
        entries[:20] = [entry._replace(lead_source_id="lab") for entry in entries[:20]]

        top, brief = _placed(entries)

        chosen = [p.entry.lead_source_id for p in (*top, *brief)]
        assert chosen.count("lab") == 4
        assert [p.entry.lead_source_id for p in top].count("lab") == 2

    def test_the_only_source_of_a_reader_fills_the_digest(self) -> None:
        assert len(_ids(_many(40, lead_source_id="lab"))) == 15

    def test_forums_alone_have_a_fifth(self) -> None:
        entries = _day()

        entries[:30] = [
            entry._replace(is_community_only=True) for entry in entries[:30]
        ]

        top, brief = _placed(entries)

        assert sum(p.entry.is_community_only for p in (*top, *brief)) == 6

    def test_individual_voices_get_their_share(self) -> None:
        entries = [
            entry._replace(has_voice=index in {0, *range(60, 80)})
            for index, entry in enumerate(_day())
        ]

        top, brief = _placed(entries)

        assert sum(p.entry.has_voice for p in (*top, *brief)) == 9
        assert sum(p.entry.has_voice for p in top) == 1

        by_rank = [p.entry.relevance for p in sorted(brief, key=lambda p: p.rank)]
        assert by_rank == sorted(by_rank, reverse=True)

    def test_voices_of_a_full_section_take_the_places_of_that_section(self) -> None:
        others = (DigestSection.MODELS, DigestSection.AGENTS, DigestSection.RESEARCH)

        entries = [
            entry._replace(section=DigestSection.POLICY, has_voice=index >= 60)
            if index < 15 or index >= 60
            else entry._replace(section=others[index % 3])
            for index, entry in enumerate(_day())
        ]

        top, brief = _placed(entries)

        chosen = [p.entry for p in (*top, *brief)]
        of_policy = [e for e in chosen if e.section is DigestSection.POLICY]
        assert len(of_policy) == 9
        assert any(entry.has_voice for entry in of_policy)

    def test_voices_of_one_source_take_no_more_than_its_share(self) -> None:
        entries = [
            entry._replace(lead_source_id="lab", has_voice=index >= 60)
            if index < 10 or index >= 60
            else entry
            for index, entry in enumerate(_day())
        ]

        top, brief = _placed(entries)

        chosen = [p.entry for p in (*top, *brief)]
        of_lab = [e for e in chosen if e.lead_source_id == "lab"]
        assert len(of_lab) == 4
        assert any(entry.has_voice for entry in of_lab)

    def test_voices_fill_a_section_that_had_nothing_else(self) -> None:
        entries = [
            entry._replace(has_voice=entry.section is DigestSection.POLICY)
            for index, entry in enumerate(_day())
            if index >= 60 or entry.section is not DigestSection.POLICY
        ]

        top, brief = _placed(entries)

        chosen = [p.entry for p in (*top, *brief)]
        assert sum(entry.section is DigestSection.POLICY for entry in chosen) == 9

    def test_voices_fill_the_share_of_a_source_that_had_nothing_else(self) -> None:
        entries = [
            entry._replace(lead_source_id="lab", has_voice=True)
            if index >= 60
            else entry
            for index, entry in enumerate(_day())
        ]

        top, brief = _placed(entries)

        chosen = [p.entry for p in (*top, *brief)]
        assert sum(entry.lead_source_id == "lab" for entry in chosen) == 4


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
