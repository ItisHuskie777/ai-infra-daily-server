"""Partition and boundary tests for keyword extraction from a headline.

A token is kept when it has at least four characters, is not a stop word and is not
known yet; at most three are returned. Each rule has a case on both sides, and a
property checks the rules together on arbitrary text.
"""

from hypothesis import given
from hypothesis import strategies as st

from app.pipeline import _keywords


class TestExtractKeywords:
    def test_keeps_the_first_three_distinctive_words_in_order(self) -> None:
        found = _keywords.extract_keywords(
            "Nvidia unveils Rubin chips with faster memory", ()
        )

        assert found == ["nvidia", "rubin", "chips"]

    def test_a_word_of_three_letters_is_dropped_and_one_of_four_is_kept(self) -> None:
        assert _keywords.extract_keywords("GPU chip", ()) == ["chip"]

    def test_stop_words_are_dropped(self) -> None:
        assert _keywords.extract_keywords("What will they launch today", ()) == [
            "launch"
        ]

    def test_words_already_known_are_dropped_whatever_their_case(self) -> None:
        found = _keywords.extract_keywords("Nvidia Rubin chips", ["NVIDIA", "chips"])

        assert found == ["rubin"]

    def test_a_repeated_word_is_returned_once(self) -> None:
        assert _keywords.extract_keywords("Rubin, RUBIN and rubin", ()) == ["rubin"]

    def test_punctuation_and_underscores_split_words(self) -> None:
        assert _keywords.extract_keywords("open_weight/models: llama-next", ()) == [
            "open",
            "weight",
            "models",
        ]

    def test_chinese_text_without_separators_is_one_token(self) -> None:
        assert _keywords.extract_keywords("英伟达发布新芯片", ()) == [
            "英伟达发布新芯片"
        ]

    def test_an_empty_title_gives_nothing(self) -> None:
        assert _keywords.extract_keywords("", ()) == []
        assert _keywords.extract_keywords("a an the", ()) == []

    @given(title=st.text(max_size=80), existing=st.lists(st.text(max_size=8)))
    def test_rules_hold_for_any_title(self, title: str, existing: list[str]) -> None:
        found = _keywords.extract_keywords(title, existing)
        known = {keyword.lower() for keyword in existing}

        assert len(found) <= 3
        assert len(set(found)) == len(found)

        for keyword in found:
            assert len(keyword) >= 4
            assert keyword == keyword.lower()
            assert keyword in title.lower()
            assert keyword not in known
            assert keyword not in _keywords._STOPWORDS

    @given(title=st.text(max_size=80))
    def test_asking_again_with_the_result_known_gives_new_words_only(
        self, title: str
    ) -> None:
        first = _keywords.extract_keywords(title, ())
        second = _keywords.extract_keywords(title, first)

        assert set(first).isdisjoint(second)
