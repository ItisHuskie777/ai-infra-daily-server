"""Partition tests for the pure decisions of tracing an article to its original.

Whether an entry is traced depends on the kinds and languages of its reports, which
split into a handful of classes; the link shortlist and the candidate pick have a
length boundary each (8 links, the candidate count). The network and model parts of
the module are left to the integration tests.
"""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app import settings
from app.models import ItemKind
from app.models import Language
from app.pipeline import originals
from app.pipeline.originals import _Candidate
from app.sources.page import Page
from app.sources.page import PageLink
from tests.unit.pipeline.builders import placement
from tests.unit.pipeline.builders import ranked_event
from tests.unit.pipeline.builders import stored_item


class TestArticlesToTrace:
    def test_chinese_media_only_is_traced(self) -> None:
        article = stored_item("a", language=Language.ZH)
        entry = placement(ranked_event("e", [article]))

        assert originals.articles_to_trace(entry) == [article]

    def test_at_most_two_articles_are_traced(self) -> None:
        articles = [
            stored_item(f"a{index}", language=Language.ZH) for index in range(3)
        ]

        entry = placement(ranked_event("e", articles))

        assert settings.ORIGINAL_ARTICLES_PER_EVENT == 2
        assert originals.articles_to_trace(entry) == articles[:2]

    def test_an_entry_with_a_primary_source_is_not_traced(self) -> None:
        entry = placement(
            ranked_event(
                "e",
                [
                    stored_item("a", language=Language.ZH),
                    stored_item("p", kind=ItemKind.PRIMARY, language=Language.ZH),
                ],
            )
        )

        assert originals.articles_to_trace(entry) == []

    @pytest.mark.parametrize("language", [Language.EN, Language.OTHER])
    def test_an_entry_with_a_report_in_another_language_is_not_traced(
        self, language: Language
    ) -> None:
        entry = placement(
            ranked_event(
                "e",
                [
                    stored_item("a", language=Language.ZH),
                    stored_item("b", language=language),
                ],
            )
        )

        assert originals.articles_to_trace(entry) == []

    def test_commentary_in_another_language_does_not_stop_the_trace(self) -> None:
        article = stored_item("a", language=Language.ZH)

        entry = placement(
            ranked_event(
                "e",
                [
                    article,
                    stored_item("c", kind=ItemKind.COMMENTARY, language=Language.EN),
                    stored_item("d", kind=ItemKind.DISCUSSION, language=Language.EN),
                ],
            )
        )

        assert originals.articles_to_trace(entry) == [article]

    def test_an_entry_without_reports_is_not_traced(self) -> None:
        entry = placement(
            ranked_event(
                "e", [stored_item("d", kind=ItemKind.DISCUSSION, language=Language.ZH)]
            )
        )

        assert originals.articles_to_trace(entry) == []

    def test_only_the_picked_items_count(self) -> None:
        article = stored_item("a", language=Language.ZH)
        english = stored_item("b", language=Language.EN)
        entry = placement(ranked_event("e", [article, english]), item_ids=[article.id])

        assert originals.articles_to_trace(entry) == [article]


def links(count: int) -> list[PageLink]:
    return [
        PageLink(url=f"https://l.example/{index}", text=f"link {index}")
        for index in range(count)
    ]


class TestShortlist:
    @pytest.mark.parametrize("count", [0, 1, 7, 8])
    def test_up_to_eight_links_are_all_kept(self, count: int) -> None:
        assert originals.shortlist(links(count)) == links(count)

    def test_nine_links_keep_the_first_five_and_the_last_three(self) -> None:
        nine = links(9)

        assert originals.shortlist(nine) == [*nine[:5], *nine[6:]]

    @given(st.integers(0, 60))
    def test_never_more_than_eight_in_page_order_without_repeats(
        self, count: int
    ) -> None:
        every = links(count)

        short = originals.shortlist(every)

        assert len(short) == min(count, 8)
        positions = [every.index(link) for link in short]
        assert positions == sorted(set(positions))

        if count > 0:  # smell: an empty page has no first link
            assert short[0] == every[0]
            assert short[-1] == every[-1]


def candidate(index: int) -> _Candidate:
    return _Candidate(
        url=f"https://c.example/{index}",
        linked_as="",
        page=Page(title="t", description="", text="", published=None, links=()),
    )


class TestPick:
    @pytest.mark.parametrize("index", [None, -1, 3, 99])
    def test_no_answer_or_a_number_outside_the_list_picks_nothing(
        self, index: int | None
    ) -> None:
        assert (
            originals._pick([candidate(0), candidate(1), candidate(2)], index) is None
        )

    @pytest.mark.parametrize("index", [0, 2])
    def test_a_number_inside_the_list_picks_that_page(self, index: int) -> None:
        pages = [candidate(0), candidate(1), candidate(2)]

        assert originals._pick(pages, index) == pages[index]

    def test_nothing_to_pick_from(self) -> None:
        assert originals._pick([], 0) is None

    def test_excerpt_at_the_limit_and_one_over(self) -> None:
        assert originals._excerpt("abcde", 5) == "abcde"
        assert originals._excerpt("abcdef", 5) == "abcde…"


class TestLeadWith:
    def test_the_original_becomes_the_first_item(self) -> None:
        article = stored_item("a", language=Language.ZH)
        original = stored_item("o", kind=ItemKind.PRIMARY)
        entry = placement(ranked_event("e", [article]))

        led = originals.lead_with(entry, original)

        assert led.event.items == (original, article)
        assert led.item_ids == (original.id, article.id)
        assert led.section is entry.section
        assert led.event.id == entry.event.id

    def test_an_original_already_in_the_entry_moves_to_the_front_once(self) -> None:
        article = stored_item("a")
        original = stored_item("o", kind=ItemKind.PRIMARY)
        entry = placement(ranked_event("e", [article, original]))

        led = originals.lead_with(entry, original)

        assert led.event.items == (original, article)
        assert led.item_ids == (original.id, article.id)


class TestWithoutSharedOriginals:
    def test_unchanged_entries_are_all_kept(self) -> None:
        before = [placement(ranked_event(name)) for name in "ab"]

        assert originals.without_shared_originals(before, before) == before

    def test_an_entry_marked_none_is_dropped(self) -> None:
        before = [placement(ranked_event(name)) for name in "ab"]

        assert originals.without_shared_originals(before, [None, before[1]]) == [
            before[1]
        ]

    def test_an_entry_whose_original_another_entry_carries_is_dropped(self) -> None:
        announcement = stored_item("announcement", kind=ItemKind.PRIMARY)
        english = placement(ranked_event("en", [announcement]))
        chinese = placement(ranked_event("zh", [stored_item("zh")]))
        traced = originals.lead_with(chinese, announcement)

        kept = originals.without_shared_originals([english, chinese], [english, traced])

        assert kept == [english]

    def test_two_entries_traced_to_one_original_keep_the_first(self) -> None:
        announcement = stored_item("announcement", kind=ItemKind.PRIMARY)
        first = placement(ranked_event("a", [stored_item("a")]))
        second = placement(ranked_event("b", [stored_item("b")]))

        traced = [
            originals.lead_with(first, announcement),
            originals.lead_with(second, announcement),
        ]

        kept = originals.without_shared_originals([first, second], traced)

        assert kept == [traced[0]]

    def test_two_entries_traced_to_different_originals_are_both_kept(self) -> None:
        first = placement(ranked_event("a", [stored_item("a")]))
        second = placement(ranked_event("b", [stored_item("b")]))

        traced = [
            originals.lead_with(first, stored_item("oa", kind=ItemKind.PRIMARY)),
            originals.lead_with(second, stored_item("ob", kind=ItemKind.PRIMARY)),
        ]

        assert originals.without_shared_originals([first, second], traced) == traced

    def test_lists_of_different_length_are_refused(self) -> None:
        before = [placement(ranked_event("a"))]

        with pytest.raises(ValueError, match="zip"):
            originals.without_shared_originals(before, [])
