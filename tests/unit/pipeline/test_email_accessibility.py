"""QR4 on the composed email: the owner can read it.

Every branch of the template is rendered here from built values (no stories, both
layouts, a Chinese story, a story in its third day, quoted takes, a failed source, the
questions at the foot) and each rendering is put through the checks of
`tests/instrumentation/accessibility.py`. The colours of the template are few, so
the pairs it may show are also written out once with the ratio each must keep.
"""

import pytest

from app import settings
from app.models import DigestSection
from app.models import Language
from app.models import SourceHealth
from app.models import Topic
from app.pipeline import compose
from app.pipeline import quiz
from app.pipeline.summarise import EventSummary
from app.pipeline.summarise import SummarisedEvent
from app.pipeline.summarise import Take
from tests.instrumentation import accessibility
from tests.instrumentation.accessibility import Page
from tests.unit.pipeline.builders import placement
from tests.unit.pipeline.builders import ranked_event
from tests.unit.pipeline.builders import stored_item
from tests.unit.pipeline.builders import thread
from tests.unit.pipeline.test_compose import composed
from tests.unit.pipeline.test_compose import health

pytestmark = pytest.mark.requirement("QR4")

# Chinese on purpose, punctuation included.
_ZH_TITLE = "实验室发布新模型"
_ZH_SUMMARY = "这家实验室今天发布了一个新的模型，速度比上一代更快。"  # noqa: RUF001


def story(
    name: str,
    *,
    language: Language = Language.EN,
    section: DigestSection = DigestSection.MODELS,
    day: int = 1,
    detailed: bool = False,
    linked: bool = True,
) -> SummarisedEvent:
    chinese = language is Language.ZH

    event = ranked_event(
        name,
        [stored_item(f"{name}-item", language=language)] if linked else [],
        topics=(Topic.MODELS, Topic.AGENTS),
        in_thread=thread(name, day_count=day) if day > 1 else None,
    )

    takes = (
        Take(
            quote="这个模型比上一代快得多"
            if chinese
            else "It is faster than the last.",
            author="A. Reader",
            url=f"https://forum.example.org/{name}/1",
            stance="supportive",
        ),
        # A take is quoted as it was written, so a Chinese story can carry an
        # English one.
        Take(
            quote="The benchmark is not public yet.",
            author=None,
            url=f"https://forum.example.org/{name}/2",
            stance="",
        ),
    )

    return SummarisedEvent(
        placement=placement(event, section=section),
        summary=EventSummary(
            title=f"{_ZH_TITLE} {name}" if chinese else f"A lab releases model {name}",
            summary=_ZH_SUMMARY if chinese else "The lab says it is faster.",
            key_claims=(
                (
                    ("速度提高了两倍", "权重已经公开")
                    if chinese
                    else ("Twice as fast.", "Open.")
                )
                if detailed
                else ()
            ),
            takes=takes if detailed else (),
            language=language,
        ),
    )


def render(case: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(settings, "DIGEST_COMPACT", not case.startswith("full"))
    sources: list[SourceHealth] = [health("alpha"), health("beta")]
    events: list[SummarisedEvent]

    match case:
        case "no stories":
            events = []
        case "compact":
            events = [
                story("a"),
                story("b", section=DigestSection.RESEARCH),
                story("c", section=DigestSection.OTHER),
            ]
        case "compact, a failed source":
            events = [story("a")]

            sources = [
                health("alpha"),
                health("beta", ok=False, error="timeout"),
                health("gamma", ok=False, error=None),
            ]
        case "compact, a story in its third day":
            events = [story("a", day=3), story("b")]
        case "compact, a Chinese story in its third day":
            events = [story("a", language=Language.ZH, day=3), story("b")]
        case "compact, a story without a link":
            events = [story("a", linked=False)]
        case "full":
            events = [story("a", detailed=True, day=2), story("b", detailed=True)]
        case "full, a Chinese story":
            events = [
                story("a", language=Language.ZH, detailed=True, day=2),
                story("b", detailed=True, section=DigestSection.POLICY),
            ]
        case _:
            raise AssertionError(case)

    return composed(
        events,
        sources=sources,
        quizzes=quiz.build_quizzes(
            [event.placement for event in events], date="2026-11-02"
        ),
    ).html


CASES = [
    "no stories",
    "compact",
    "compact, a failed source",
    "compact, a story in its third day",
    "compact, a Chinese story in its third day",
    "compact, a story without a link",
    "full",
    "full, a Chinese story",
]


class TestEveryBranchIsRendered:
    def test_the_cases_reach_each_optional_part_of_the_template(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A check that passes on a part that was never rendered says nothing."""

        rendered = "\n".join(render(case, monkeypatch) for case in CASES)

        for part in (
            "Nothing new since the last email.",
            "Day 3 of this story",
            "Different takes",
            "<li>Twice as fast.</li>",
            "unattributed",
            "supportive",
            "Feedback:",
            "pin thread",
            "Shape tomorrow",
            "These failed and were skipped:",
            "unknown error",
            "All 2 sources were read.",
            'lang="zh"',
            "<blockquote",
        ):
            assert part in rendered, part


class TestTheHtmlPart:
    @pytest.mark.parametrize("case", CASES)
    def test_text_and_background_keep_a_contrast_of_four_and_a_half_to_one(
        self, case: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        page = Page(render(case, monkeypatch))

        assert accessibility.low_contrast(page) == []

    def test_the_pairs_of_the_template_and_their_ratios(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every pair any case shows, written out. A colour changed in the template
        changes this table, and whoever changes it sees the ratio it must keep."""

        pairs: dict[tuple[str, str], float] = {}

        for case in CASES:
            pairs.update(accessibility.contrast_pairs(Page(render(case, monkeypatch))))

        assert {pair: round(ratio, 2) for pair, ratio in pairs.items()} == {
            ("#1f2937", "#ffffff"): 14.68,  # body text
            ("#1f2937", "#f9fafb"): 14.05,  # the questions, on their box
            ("#1f2933", "#f9fafb"): 14.12,  # an answer to tap
            ("#374151", "#ffffff"): 10.31,  # a quoted take
            ("#1d4ed8", "#ffffff"): 6.7,  # a headline link
            ("#92400e", "#fef3c7"): 6.37,  # the "Day N" badge
            ("#6b7280", "#ffffff"): 4.83,  # the date, the footer, the small links
            ("#6b7280", "#f9fafb"): 4.63,  # the hint above the questions
        }

    @pytest.mark.parametrize("case", CASES)
    def test_every_image_has_a_text_alternative(
        self, case: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        page = Page(render(case, monkeypatch))

        assert accessibility.images_without_alternative(page) == []

    @pytest.mark.parametrize("case", CASES)
    def test_every_link_says_where_it_goes(
        self, case: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        page = Page(render(case, monkeypatch))

        assert accessibility.unclear_links(page) == []

    @pytest.mark.parametrize("case", CASES)
    def test_the_headings_go_down_one_level_at_a_time(
        self, case: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        page = Page(render(case, monkeypatch))

        assert accessibility.heading_problems(page) == []
        assert page.headings()[0].text == "AI Infra Daily"

    @pytest.mark.parametrize("case", CASES)
    def test_every_text_is_in_the_language_declared_for_it(
        self, case: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        page = Page(render(case, monkeypatch))

        assert accessibility.language_problems(page) == []

    def test_the_email_declares_english_and_a_chinese_story_declares_chinese(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        page = Page(render("full, a Chinese story", monkeypatch))
        (root,) = [node for node in page.nodes if node.tag == "html"]

        declared = {
            text: page.language(node)
            for node, text in page.texts()
            if text.startswith((_ZH_TITLE, "A lab releases", _ZH_SUMMARY[:6]))
        }

        assert root.attributes["lang"] == "en"

        assert declared == {
            f"{_ZH_TITLE} a": "zh",
            _ZH_SUMMARY: "zh",
            "A lab releases model b": "en",
        }


class TestTheTextPart:
    @pytest.mark.parametrize("case", CASES)
    def test_it_has_every_headline_and_every_link_of_the_html_part(
        self, case: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        html = render(case, monkeypatch)

        text = compose.plain_text(html)

        assert accessibility.text_part_problems(Page(html), text) == []
        assert text.strip() != ""


class TestHowTheTextPartIsWritten:
    def test_a_story_reads_as_headline_address_and_summary(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        text = compose.plain_text(render("compact, a failed source", monkeypatch))

        assert text.split("\n\nShape tomorrow's email\n")[0] == (
            "AI Infra Daily\n"
            "2 November 2026 · 1 story\n"
            "\n"
            "Models and releases\n"
            "\n"
            "A lab releases model a\n"
            "https://alpha.example.org/a-item\n"
            "The lab says it is faster."
        )

        assert text.endswith(
            "\n\nSources\n"
            "1 of 3 sources were read. These failed and were skipped:\n"
            "- Source beta: timeout\n"
            "- Source gamma: unknown error\n"
        )

    def test_a_take_keeps_its_quote_its_author_and_its_address_on_three_lines(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        text = compose.plain_text(render("full", monkeypatch))

        assert (
            "Day 2 of this story\n"
            "A lab releases model a\n"
            "https://alpha.example.org/a-item\n"
            "The lab says it is faster.\n"
            "- Twice as fast.\n"
            "- Open.\n"
            "Different takes\n"
            "“It is faster than the last.”\n"
            "A. Reader · supportive\n"
            "source\n"
            "https://forum.example.org/a/1\n"
            "“The benchmark is not public yet.”\n"
            "unattributed\n"
            "source\n"
            "https://forum.example.org/a/2\n"
            "Feedback:\n"
            "more like this\n"
            "https://digest.example.org/feedback?token="
        ) in text

    def test_nothing_of_the_head_or_the_markup_is_in_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        html = render("full, a Chinese story", monkeypatch)

        text = compose.plain_text(html)

        assert "<title>AI Infra Daily, 2 November 2026:" in html
        assert "AI Infra Daily, 2 November 2026:" not in text
        assert "<" not in text
        assert "&amp;" not in text
        assert "&signal=more_like_this&event=evt-a" in text

    def test_text_that_looks_like_markup_stays_text(self) -> None:
        """A headline is escaped in the HTML part. In the text part it is the
        headline again, and nothing in it is read as a tag."""

        html = (
            '<html><body><h1>Daily</h1><h3><a href="https://a.example/1?x=1&amp;y=2">'
            "Why x &lt; y &amp; y &gt; z</a></h3><p>Tom &amp; Jerry</p></body></html>"
        )

        assert compose.plain_text(html) == (
            "Daily\nWhy x < y & y > z\nhttps://a.example/1?x=1&y=2\nTom & Jerry\n"
        )

    def test_an_email_without_a_body_is_an_empty_line(self) -> None:
        assert compose.plain_text("<html><head><title>t</title></head></html>") == "\n"


class TestTheLanguageOfAQuote:
    @pytest.mark.parametrize(
        ("text", "story", "expected"),
        [
            ("The benchmark is not public yet.", Language.ZH, "en"),
            ("这个模型比上一代快得多", Language.EN, "zh"),
            ("这个模型比上一代快得多", Language.ZH, "zh"),
            ("", Language.ZH, "zh"),
            ("2x", Language.ZH, "en"),
            ("+1 !!", Language.ZH, "zh"),
            ("+1 !!", Language.EN, "en"),
        ],
    )
    def test_it_is_the_quotes_own_and_the_storys_when_the_quote_cannot_tell(
        self, text: str, story: Language, expected: str
    ) -> None:
        assert compose._text_language(text, story) == expected

    def test_a_quote_and_its_stance_carry_their_language_in_the_email(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        html = render("full, a Chinese story", monkeypatch)

        assert '<span lang="zh">&ldquo;这个模型比上一代快得多&rdquo;</span>' in html

        assert (
            '<span lang="en">&ldquo;The benchmark is not public yet.&rdquo;</span>'
            in html
        )

        assert '<span lang="en">supportive</span>' in html
