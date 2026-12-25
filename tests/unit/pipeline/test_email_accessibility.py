"""QR4 on the digest email: every branch of the templates is rendered from built values
and both parts are checked, the HTML part for what a screen reader and a reader with low
vision need, the text part for having the same headlines and links."""

import pytest

from app.models import FeedbackSignal
from app.models import Language
from app.models import QuizQuestion
from app.pipeline import render
from app.pipeline.quiz import Quiz
from app.pipeline.quiz import QuizOption
from app.pipeline.render import EntryContent
from app.pipeline.render import EntryTake
from app.pipeline.render import RenderedEmail
from tests.instrumentation import accessibility
from tests.instrumentation.accessibility import Page
from tests.unit.pipeline.test_render import entry
from tests.unit.pipeline.test_render import rendered

pytestmark = pytest.mark.requirement("QR4")

_ZH_TITLE = "这家实验室发布了新模型"
_ZH_SUMMARY = "新模型比上一代更快。"
_ZH_QUOTE = "这个模型比上一代快得多"
_QUIZ = Quiz(
    question=QuizQuestion.LENGTH,
    prompt="How was the length?",
    options=(QuizOption(answer="less", label="Too long"),),
)
_PLAIN = EntryContent(
    headline="A lab releases a model",
    summary="The lab says it is faster.",
    language=Language.EN,
    url="https://lab.example.org/a",
)
_CHINESE = EntryContent(
    headline=_ZH_TITLE,
    summary=_ZH_SUMMARY,
    language=Language.ZH,
    url="https://lab.example.org/b",
    day_count=2,
    takes=(
        EntryTake(
            quote=_ZH_QUOTE,
            language=Language.ZH,
            author="A. Reader",
            url="https://forum.example.org/1",
            stance="supportive",
        ),
        # A take is quoted as it was written, so a Chinese story can carry an English
        # one.
        EntryTake(
            quote="The benchmark is not public yet.",
            language=Language.EN,
            author="unattributed",
            url="https://forum.example.org/2",
            stance="",
        ),
    ),
    feedback=tuple(FeedbackSignal),
)
_CASES = {
    "one plain story": ((_PLAIN,), ()),
    "a Chinese story with takes": ((_CHINESE,), (_QUIZ,)),
    "both": ((_PLAIN, _CHINESE), (_QUIZ,)),
    "a story without an address": ((_PLAIN.model_copy(update={"url": None}),), ()),
    "nothing": ((), ()),
}

_RATIOS = {
    ("#1d4ed8", "#ffffff"): 6.7,
    ("#1f2933", "#f9fafb"): 14.12,
    ("#1f2937", "#f9fafb"): 14.05,
    ("#1f2937", "#ffffff"): 14.68,
    ("#374151", "#ffffff"): 10.31,
    ("#6b7280", "#f9fafb"): 4.63,
    ("#6b7280", "#ffffff"): 4.83,
    ("#92400e", "#fef3c7"): 6.37,
}


def _email(case: str) -> RenderedEmail:
    contents, quizzes = _CASES[case]

    return rendered(
        *(
            entry(content, name=f"event-{index}")
            for index, content in enumerate(contents)
        ),
        quizzes=quizzes,
    )


@pytest.mark.parametrize("case", _CASES)
def test_the_html_part_passes_every_check(case: str) -> None:
    assert accessibility.problems(_email(case).html) == []


@pytest.mark.parametrize("case", _CASES)
def test_the_text_part_has_every_headline_and_link_of_the_html_part(case: str) -> None:
    email = _email(case)

    assert accessibility.text_part_problems(Page(email.html), email.text) == []
    assert email.text.strip() != ""


def test_the_colours_of_the_templates_and_their_ratios() -> None:
    """A colour changed in a template changes this table, and whoever changes it sees
    the ratio it must keep."""

    pairs = accessibility.contrast_pairs(Page(_email("both").html))

    assert {pair: round(ratio, 2) for pair, ratio in pairs.items()} == _RATIOS


def test_a_chinese_story_and_each_quote_declare_their_own_language() -> None:
    page = Page(_email("both").html)

    declared = {text.strip("“”"): page.language(node) for node, text in page.texts()}

    assert declared["A lab releases a model"] == "en"
    assert declared[_ZH_TITLE] == "zh"
    assert declared[_ZH_SUMMARY] == "zh"
    assert declared[_ZH_QUOTE] == "zh"
    assert declared["The benchmark is not public yet."] == "en"
    assert declared["supportive"] == "en"


def test_the_language_of_the_module_is_what_the_entry_says() -> None:
    fragment = render.render_entry_fragment(_CHINESE)

    assert '<h3 lang="zh"' in fragment.html
