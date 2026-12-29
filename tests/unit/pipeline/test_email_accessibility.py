"""QR4 on the digest email: every branch of the templates is rendered from built values
and both parts are checked, the HTML part for what a screen reader and a reader with low
vision need, the text part for having the same headlines and links."""

import pytest

from app.models import EntryView
from app.models import Language
from app.models import QuizQuestion
from app.models import ReaderLanguage
from app.models import TakeView
from app.pipeline.quiz import Quiz
from app.pipeline.render import RenderedEmail
from tests.instrumentation import accessibility
from tests.instrumentation.accessibility import Page
from tests.unit.pipeline.test_render import entry
from tests.unit.pipeline.test_render import rendered

pytestmark = pytest.mark.requirement("QR4")

_ZH_TITLE = "这家实验室发布了新模型"
_ZH_SUMMARY = "新模型比上一代更快。"
_ZH_QUOTE = "这个模型比上一代快得多"
_QUIZ = Quiz(question=QuizQuestion.LENGTH, answers=("less", "same"))
_PLAIN = EntryView(
    title="A lab releases a model",
    summary="The lab says it is faster.",
    language=Language.EN,
    url="https://lab.example.org/a",
    domain="lab.example.org",
)
_CHINESE = EntryView(
    title=_ZH_TITLE,
    summary=_ZH_SUMMARY,
    language=Language.ZH,
    url="https://lab.example.org/b",
    domain="lab.example.org",
    day_number=2,
    takes=(
        TakeView(
            quote=_ZH_QUOTE,
            language=Language.ZH,
            author="A. Reader",
            url="https://forum.example.org/1",
            stance="supportive",
        ),
        # A take is quoted as it was written, so a Chinese story can carry an English
        # one.
        TakeView(
            quote="The benchmark is not public yet.",
            language=Language.EN,
            author="",
            url="https://forum.example.org/2",
        ),
    ),
)
_CASES = {
    "one plain story": ((_PLAIN,), (), ()),
    "a Chinese story with takes": ((_CHINESE,), (), (_QUIZ,)),
    "both, at the top and in brief": (
        (_PLAIN, _CHINESE),
        (_PLAIN, _CHINESE),
        (_QUIZ,),
    ),
    "stories without an address": (
        (_PLAIN.model_copy(update={"url": None, "domain": None}),),
        (_PLAIN.model_copy(update={"url": None, "domain": None}),),
        (),
    ),
    "nothing": ((), (), ()),
}
_FULL = "both, at the top and in brief"
_LIGHT = {
    ("#0a5566", "#ffffff"): 8.39,
    ("#142024", "#ffffff"): 16.64,
    ("#4e5d63", "#ffffff"): 6.84,
}
_DARK = {
    ("#84cbda", "#151d20"): 9.39,
    ("#a3b2b8", "#151d20"): 7.83,
    ("#e4ebed", "#151d20"): 14.17,
}


def _email(case: str, language: ReaderLanguage = ReaderLanguage.EN) -> RenderedEmail:
    top, brief, quizzes = _CASES[case]

    return rendered(
        *(entry(view, name=f"top-{index}") for index, view in enumerate(top)),
        brief=tuple(
            entry(view, name=f"brief-{index}") for index, view in enumerate(brief)
        ),
        quizzes=quizzes,
        language=language,
    )


@pytest.mark.parametrize("language", ReaderLanguage)
@pytest.mark.parametrize("case", _CASES)
def test_the_html_part_passes_every_check_in_light_and_in_dark(
    case: str, language: ReaderLanguage
) -> None:
    html = _email(case, language).html

    # The name of a commenter is in no language.
    problems = [
        problem
        for problem in accessibility.problems(html)
        if not problem.startswith("'A. Reader'")
    ]

    assert Page(html).has_dark
    assert problems == []


@pytest.mark.parametrize("case", _CASES)
def test_the_text_part_has_every_headline_and_link_of_the_html_part(case: str) -> None:
    email = _email(case)

    assert accessibility.text_part_problems(Page(email.html), email.text) == []
    assert email.text.strip() != ""


@pytest.mark.parametrize(("is_dark", "expected"), [(False, _LIGHT), (True, _DARK)])
def test_the_colours_of_the_templates_and_their_ratios(
    *, is_dark: bool, expected: dict[tuple[str, str], float]
) -> None:
    """A colour changed in a template changes these tables, and whoever changes it sees
    the ratio it must keep."""

    page = Page(_email(_FULL).html, is_dark=is_dark)
    pairs = accessibility.contrast_pairs(page)

    assert {pair: round(ratio, 2) for pair, ratio in pairs.items()} == expected


def test_a_chinese_story_and_each_quote_declare_their_own_language() -> None:
    page = Page(_email(_FULL).html)

    declared = {text.strip("“”"): page.language(node) for node, text in page.texts()}

    assert declared["A lab releases a model"] == "en"
    assert declared[_ZH_TITLE] == "zh"
    assert declared[_ZH_SUMMARY] == "zh"
    assert declared[_ZH_QUOTE] == "zh"
    assert declared["The benchmark is not public yet."] == "en"
    assert declared["\u00b7 supportive"] == "en"
