"""Partition tests and properties for the house-style clean-up.

`tidy` is a chain of regular-expression rewrites. Each rewrite gets one example per
class of input (range dash, paired dashes, spaced dash, quotes, language). The claims
that must hold for every text (no dash is left, a second pass changes nothing) are
checked as properties over text built from the characters the rewrites react to.
"""

# ruff: noqa: RUF001
# Chinese punctuation and typographic dashes and quotes are the inputs under test.

import itertools

import pytest
from hypothesis import example
from hypothesis import given
from hypothesis import strategies as st

from app.models import Language
from app.pipeline import _style

EN_DASH = "–"
EM_DASH = "—"
texts = st.text(
    alphabet=st.sampled_from([*"ab 12-.,", EN_DASH, EM_DASH, "“", "’", "\n", "\t"]),
    max_size=40,
)
texts_on_one_line = st.text(
    alphabet=st.sampled_from([*"ab 12.,", EN_DASH, EM_DASH, "\u201c", "\u2019"]),
    max_size=40,
)
# A line break and a comma in turn, at either end: the shape that took one pass each.
edge_units = st.lists(
    st.sampled_from(["\n,", ",\n", "\n，", " ,", "\n", ","]), max_size=30
)
edges = st.builds(
    lambda head, body, tail: "".join(head) + body + "".join(tail),
    edge_units,
    st.sampled_from(["a", "a\n,b", f"a {EM_DASH} b"]),
    edge_units,
)
languages = st.sampled_from(Language)
REACTIVE = [" ", "\n", "\t", "-", EM_DASH, ",", "，", "a", "1", "r/", "“"]


class TestTidy:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("plain words", "plain words"),
            ("  padded  ", "padded"),
            (f"pages 10{EN_DASH}20", "pages 10-20"),
            (f"a{EM_DASH}b", "a-b"),
            (
                f"the model {EM_DASH} a small one {EM_DASH} is fast",
                "the model (a small one) is fast",
            ),
            (f"it works {EM_DASH} mostly", "it works, mostly"),
            ("it works -- mostly", "it works, mostly"),
            ("it works - mostly", "it works, mostly"),
            ("well-known and state-of-the-art", "well-known and state-of-the-art"),
            ("“quoted” and it’s", '"quoted" and it\'s'),
            ("a r/LocalLLaMA post", "an r/LocalLLaMA post"),
            ("A r/MachineLearning thread", "An r/MachineLearning thread"),
            ("a  lot   of\tspace", "a lot of space"),
            ("one , two", "one, two"),
            (f"{EM_DASH} leading and trailing {EM_DASH}", "(leading and trailing)"),
        ],
    )
    def test_english_text(self, text: str, expected: str) -> None:
        assert _style.tidy(text, Language.EN) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (f"模型{EM_DASH}{EM_DASH}发布", "模型，发布"),
            (f"模型 {EM_DASH} 很快 {EM_DASH} 发布", "模型，很快，发布"),
            ("“引号”", "“引号”"),
            ("a r/LocalLLaMA 帖子", "a r/LocalLLaMA 帖子"),
            (f"10{EN_DASH}20 页", "10-20 页"),
        ],
    )
    def test_chinese_text_keeps_its_quotes_and_uses_its_own_comma(
        self, text: str, expected: str
    ) -> None:
        assert _style.tidy(text, Language.ZH) == expected

    def test_other_languages_are_treated_as_english(self) -> None:
        text = f"“un modèle” {EM_DASH} rapide"

        assert _style.tidy(text, Language.OTHER) == _style.tidy(text, Language.EN)
        assert _style.tidy(text, Language.OTHER) == '"un modèle", rapide'

    @given(text=texts, language=languages)
    def test_no_en_or_em_dash_is_left(self, text: str, language: Language) -> None:
        tidied = _style.tidy(text, language)

        assert EN_DASH not in tidied
        assert EM_DASH not in tidied

    @given(text=texts, language=languages)
    def test_the_result_has_no_outer_space_or_comma_and_no_double_space(
        self, text: str, language: Language
    ) -> None:
        tidied = _style.tidy(text, language)

        assert tidied == tidied.strip(" ,，")
        assert "  " not in tidied
        assert "\t" not in tidied

    @given(text=texts_on_one_line, language=languages)
    def test_tidying_twice_changes_nothing_more(
        self, text: str, language: Language
    ) -> None:
        once = _style.tidy(text, language)

        assert _style.tidy(once, language) == once

    @given(text=texts, language=languages)
    @example(text="1\n,", language=Language.EN)
    @example(text="1\u2013- 1", language=Language.EN)
    def test_tidying_twice_changes_nothing_more_for_any_text(
        self, text: str, language: Language
    ) -> None:
        once = _style.tidy(text, language)

        assert _style.tidy(once, language) == once

    @pytest.mark.parametrize("language", list(Language))
    @pytest.mark.parametrize("tail", ["\n,", ",\n", "\n，", "\t\n ,"])
    @pytest.mark.parametrize("repeats", [1, 8, 9, 10, 40])
    def test_a_tail_of_line_breaks_and_commas_of_any_length_is_removed(
        self, language: Language, tail: str, repeats: int
    ) -> None:
        """Each pass used to remove one line break or one comma from the end and the
        passes stopped at nine, so a tail of ten was left half removed and tidying
        the result again changed it. Found by counting passes over every text of up
        to six of the characters the rewrites react to: the count grew with the
        length of such a tail."""

        text = "a" + tail * repeats

        tidied = _style.tidy(text, language)

        assert tidied == "a"
        assert _style.tidy(tidied, language) == tidied

    @pytest.mark.parametrize("language", list(Language))
    def test_a_head_of_line_breaks_and_commas_of_any_length_is_removed(
        self, language: Language
    ) -> None:
        assert _style.tidy(",\n" * 10 + "a", language) == "a"

    @given(text=edges, language=languages)
    def test_one_more_pass_changes_nothing_for_text_with_long_edges(
        self, text: str, language: Language
    ) -> None:
        once = _style.tidy(text, language)

        assert _style.tidy(once, language) == once

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("a\tr/LocalLLaMA post", "an r/LocalLLaMA post"),
            ("a  r/LocalLLaMA post", "an r/LocalLLaMA post"),
            ("one - - two", "one,, two"),
            ("one - - - - two", "one, -,, two"),
        ],
    )
    def test_text_that_needs_the_second_pass(self, text: str, expected: str) -> None:
        """The two ways one pass leaves work behind, which is why `tidy` makes two."""

        assert _style._tidy_once(text, Language.EN) != expected
        assert _style.tidy(text, Language.EN) == expected

    @pytest.mark.parametrize("language", list(Language))
    def test_a_third_pass_changes_nothing_for_any_short_text(
        self, language: Language
    ) -> None:
        """`tidy` makes two passes and no more. This checks every text of up to five
        of the characters the rewrites react to, so the claim rests on more than the
        argument in the comment there."""

        unsettled = [
            text
            for length in range(1, 6)
            for text in map("".join, itertools.product(REACTIVE, repeat=length))
            if _style._tidy_once(_style.tidy(text, language), language)
            != _style.tidy(text, language)
        ]

        assert unsettled == []

    @given(text=st.text(alphabet="abc 123.'\"", max_size=30))
    def test_text_without_dashes_or_runs_of_space_only_loses_its_edges(
        self, text: str
    ) -> None:
        single_spaced = " ".join(text.split(" "))

        assert _style.tidy(single_spaced, Language.EN) == _style.tidy(
            single_spaced.strip(), Language.EN
        )


class TestTidyHeadline:
    @pytest.mark.parametrize(
        ("title", "language", "expected"),
        [
            ("A model ships.", Language.EN, "A model ships"),
            ("A model ships", Language.EN, "A model ships"),
            ("A model ships...", Language.EN, "A model ships"),
            ("模型发布。", Language.ZH, "模型发布"),
            ("Is it out?", Language.EN, "Is it out?"),
            (f"Launch {EM_DASH} today.", Language.EN, "Launch, today"),
        ],
    )
    def test_the_final_stop_is_removed(
        self, title: str, language: Language, expected: str
    ) -> None:
        assert _style.tidy_headline(title, language) == expected

    @given(text=texts, language=languages)
    def test_a_headline_never_ends_in_a_full_stop(
        self, text: str, language: Language
    ) -> None:
        headline = _style.tidy_headline(text, language)

        assert not headline.endswith((".", "。"))
