"""Example tests for the parts of the email that carry requirements: the "Day N"
badge (FR4.1), the failed sources in the footer (FR1.5), the grouping by category
(FR5.6) and the signed links (FR7.2).

The badge and the footer have a boundary each (day 1 against day 2, no failed source
against one). The links are checked by round trip: every token found in the rendered
HTML must verify for the action its own link names and for no other.
"""

import re
from datetime import UTC
from datetime import datetime
from html import unescape
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import pytest

from app import settings
from app.models import DigestSection
from app.models import ItemKind
from app.models import Language
from app.models import QuizQuestion
from app.models import RankedEvent
from app.models import SourceHealth
from app.models import Topic
from app.pipeline import compose
from app.pipeline import feedback_token
from app.pipeline import quiz
from app.pipeline.summarise import EventSummary
from app.pipeline.summarise import SummarisedEvent
from app.pipeline.summarise import Take
from tests.unit.pipeline.builders import placement
from tests.unit.pipeline.builders import ranked_event
from tests.unit.pipeline.builders import stored_item
from tests.unit.pipeline.builders import thread

SECRET = "compose-test-secret"
DIGEST_ID = "digest-1"
EXPIRES = datetime(2026, 11, 16, tzinfo=UTC)
NOW = datetime(2026, 11, 2, tzinfo=UTC)
DATE = "2026-11-02"


def sign(scope: str) -> str:
    return feedback_token.sign(
        SECRET, digest_id=DIGEST_ID, expires_at=EXPIRES, scope=scope
    )


def summarised(
    event: RankedEvent,
    *,
    title: str = "A headline",
    section: DigestSection = DigestSection.MODELS,
) -> SummarisedEvent:
    return SummarisedEvent(
        placement=placement(event, section=section),
        summary=EventSummary(
            title=title,
            summary="A summary.",
            key_claims=(),
            takes=(),
            language=Language.EN,
        ),
    )


def health(name: str, *, ok: bool = True, error: str | None = None) -> SourceHealth:
    return SourceHealth(
        source_id=name, name=f"Source {name}", ok=ok, error=error, item_count=1
    )


def composed(
    events: list[SummarisedEvent],
    *,
    sources: list[SourceHealth] | None = None,
    quizzes: list[quiz.Quiz] | None = None,
) -> compose.ComposedDigest:
    return compose.compose_digest_html(
        date=DATE,
        events=events,
        health=sources or [],
        feedback_base_url="https://digest.example.org/",
        sign_link=sign,
        quizzes=quizzes or [],
    )


def body_of(html: str) -> str:
    """The email without its head, whose title repeats the lead headline."""

    return html.split("<body", 1)[1]


def links(html: str, path: str) -> list[dict[str, str]]:
    """The query parameters of every link in `html` that goes to `path`."""

    found: list[dict[str, str]] = []

    for href in re.findall(r'href="([^"]+)"', html):
        parts = urlsplit(unescape(href))

        if parts.path == path:
            found.append(
                {key: values[0] for key, values in parse_qs(parts.query).items()}
            )

    return found


@pytest.mark.requirement("FR4.1")
class TestDayBadge:
    def test_no_thread_has_no_badge(self) -> None:
        assert compose._day_badge(None) is None

    def test_the_first_day_has_no_badge(self) -> None:
        assert compose._day_badge(thread("a", day_count=1)) is None

    @pytest.mark.parametrize("days", [2, 3, 14])
    def test_from_the_second_day_the_badge_names_the_day(self, days: int) -> None:
        assert (
            compose._day_badge(thread("a", day_count=days))
            == f"Day {days} of this story"
        )

    def test_the_badge_is_in_the_email_only_for_the_running_story(self) -> None:
        running = ranked_event("run", in_thread=thread("run", day_count=3))
        new = ranked_event("new", in_thread=thread("new", day_count=1))

        html = composed([summarised(running), summarised(new)]).html

        assert html.count("of this story") == 1
        assert "Day 3 of this story" in html


class TestSubject:
    def test_date_label(self) -> None:
        assert compose._date_label("2026-11-02") == "2 November 2026"
        assert compose._date_label("2026-01-31") == "31 January 2026"

    def test_without_events_the_subject_is_name_and_date(self) -> None:
        digest = composed([])

        assert digest.subject == "AI Infra Daily, 2 November 2026"
        assert "Nothing new since the last email." in digest.html
        assert "0 stories" in digest.html

    def test_the_highest_scoring_headline_goes_in_the_subject(self) -> None:
        low = summarised(ranked_event("low", score=0.2), title="Low story")
        high = summarised(ranked_event("high", score=0.9), title="High story")

        digest = composed([low, high])

        assert digest.subject == "AI Infra Daily, 2 November 2026: High story"

        assert (
            "<title>AI Infra Daily, 2 November 2026: High story</title>" in digest.html
        )

    @pytest.mark.parametrize(("count", "label"), [(1, "1 story"), (2, "2 stories")])
    def test_story_count(self, count: int, label: str) -> None:
        events = [summarised(ranked_event(f"e{index}")) for index in range(count)]

        assert f"&middot; {label}</p>" in composed(events).html


@pytest.mark.requirement("FR5.6")
class TestSections:
    def test_sections_follow_the_fixed_order_and_empty_ones_are_left_out(self) -> None:
        events = [
            summarised(
                ranked_event("p"), title="Policy story", section=DigestSection.POLICY
            ),
            summarised(
                ranked_event("m"), title="Model story", section=DigestSection.MODELS
            ),
            summarised(
                ranked_event("o"), title="Other story", section=DigestSection.OTHER
            ),
        ]

        html = body_of(composed(events).html)

        headings = re.findall(r"<h2[^>]*>([^<]+)</h2>", html)

        assert headings == [
            "Models and releases",
            "Policy and safety",
            "Other",
            "Sources",
        ]

        assert (
            html.index("Model story")
            < html.index("Policy story")
            < html.index("Other story")
        )

    def test_events_keep_their_order_inside_a_section(self) -> None:
        events = [
            summarised(ranked_event("a", score=0.1), title="First placed"),
            summarised(ranked_event("b", score=0.9), title="Second placed"),
        ]

        html = body_of(composed(events).html)

        assert html.index("First placed") < html.index("Second placed")

    def test_every_section_has_a_title(self) -> None:
        assert set(compose._SECTION_TITLES) == set(DigestSection)


@pytest.mark.requirement("FR1.5")
class TestSourceFooter:
    def test_all_sources_read(self) -> None:
        html = composed([], sources=[health("a"), health("b"), health("c")]).html

        assert "All 3 sources were read." in html
        assert "failed and were skipped" not in html

    def test_failed_sources_are_named_with_their_error(self) -> None:
        html = composed(
            [],
            sources=[
                health("a"),
                health("b", ok=False, error="fetch_failed"),
                health("c", ok=False, error=None),
            ],
        ).html

        assert "1 of 3 sources were read." in html
        assert "<li>Source b: fetch_failed</li>" in html
        assert "<li>Source c: unknown error</li>" in html
        assert "Source a" not in html


class TestHeadlineLink:
    def test_the_headline_links_to_the_primary_item_first(self) -> None:
        media = stored_item("media", kind=ItemKind.MEDIA)
        primary = stored_item("primary", kind=ItemKind.PRIMARY)
        discussion = stored_item("discussion", kind=ItemKind.DISCUSSION)
        entry = placement(ranked_event("e", [discussion, media, primary]))

        assert compose._primary_item(entry) == primary

    def test_then_to_a_media_item_then_to_whatever_comes_first(self) -> None:
        media = stored_item("media", kind=ItemKind.MEDIA)
        discussion = stored_item("discussion", kind=ItemKind.DISCUSSION)
        commentary = stored_item("commentary", kind=ItemKind.COMMENTARY)

        assert (
            compose._primary_item(placement(ranked_event("e", [discussion, media])))
            == media
        )

        assert (
            compose._primary_item(
                placement(ranked_event("e", [discussion, commentary]))
            )
            == discussion
        )

        assert compose._primary_item(placement(ranked_event("e", []))) is None

    def test_text_from_the_model_is_escaped_in_the_email(self) -> None:
        event = summarised(ranked_event("e"), title='<script>alert("x")</script>')

        html = composed([event]).html

        assert "<script>" not in html
        assert "&lt;script&gt;" in html


class TestTakes:
    def test_a_take_names_its_author_and_one_without_is_marked(self) -> None:
        event = summarised(ranked_event("e"))

        takes = (
            Take(
                quote="It ships.",
                author="Ada",
                url="https://a.example.org/1",
                stance="keen",
            ),
            Take(
                quote="It will not.",
                author=None,
                url="https://a.example.org/2",
                stance="",
            ),
        )

        event = event.model_copy(
            update={"summary": event.summary.model_copy(update={"takes": takes})}
        )

        html = composed([event]).html

        # The line under each quote, up to its link, with the mark-up taken out: the
        # stance has a language of its own (QR4).
        lines = re.findall(r'<span style="display:block[^>]*>(.*?)<a', html)

        assert [re.sub(r"<[^>]+>", "", line) for line in lines] == [
            "Ada &middot; keen &middot; ",
            "unattributed &middot; ",
        ]


@pytest.mark.requirement("FR7.2")
class TestSignedLinks:
    def test_every_quiz_link_verifies_for_its_own_answer_only(self) -> None:
        events = [
            summarised(ranked_event("a", topics=[Topic.MODELS])),
            summarised(ranked_event("b", topics=[Topic.POLICY])),
        ]

        quizzes = quiz.build_quizzes([event.placement for event in events], date=DATE)

        html = composed(events, quizzes=quizzes).html

        found = links(html, "/quiz")

        offered = [
            (asked.question.value, option.answer)
            for asked in quizzes
            for option in asked.options
        ]

        assert [(link["question"], link["answer"]) for link in found] == offered
        assert len(found) >= 3

        for link in found:
            claims = feedback_token.verify(
                SECRET,
                link["token"],
                now=NOW,
                scope=feedback_token.quiz_scope(link["question"], link["answer"]),
            )

            assert claims == feedback_token.FeedbackClaims(
                digest_id=DIGEST_ID, expires_at=EXPIRES
            )

            for question, answer in offered:
                # smell: every other answer; the link's own answer is checked above
                if (question, answer) != (link["question"], link["answer"]):
                    assert (
                        feedback_token.verify(
                            SECRET,
                            link["token"],
                            now=NOW,
                            scope=feedback_token.quiz_scope(question, answer),
                        )
                        is feedback_token.FeedbackTokenError.WRONG_SCOPE
                    )

    def test_quiz_links_start_at_the_base_url_without_a_double_slash(self) -> None:
        quizzes = quiz.build_quizzes([], date=DATE)

        html = composed([], quizzes=quizzes).html

        assert 'href="https://digest.example.org/quiz?' in html
        assert "example.org//quiz" not in html
        assert quizzes[0].question in set(QuizQuestion)

    def test_the_compact_digest_has_no_feedback_links(self) -> None:
        assert settings.DIGEST_COMPACT is True

        html = composed([summarised(ranked_event("e"))]).html

        assert links(html, "/feedback") == []

    def test_the_full_digest_signs_one_link_per_signal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "DIGEST_COMPACT", False)
        lead = stored_item("lead", source_id="alpha")
        plain = summarised(ranked_event("plain", [lead]))

        threaded = summarised(
            ranked_event(
                "threaded", [stored_item("t", source_id="beta")], in_thread=thread("t")
            )
        )

        html = composed([plain, threaded]).html

        found = links(html, "/feedback")

        assert [(link["event"], link["signal"]) for link in found] == [
            ("evt-plain", "more_like_this"),
            ("evt-plain", "less_like_this"),
            ("evt-plain", "mute_source"),
            ("evt-threaded", "more_like_this"),
            ("evt-threaded", "less_like_this"),
            ("evt-threaded", "mute_source"),
            ("evt-threaded", "pin_thread"),
        ]

        assert found[0]["source"] == "alpha"
        assert found[0]["item"] == lead.id

        for link in found:
            scope = feedback_token.feedback_scope(
                link["signal"], link["event"], link["source"], link["item"]
            )

            assert feedback_token.verify(
                SECRET, link["token"], now=NOW, scope=scope
            ) == feedback_token.FeedbackClaims(digest_id=DIGEST_ID, expires_at=EXPIRES)

        tokens = [link["token"] for link in found]
        assert len(set(tokens)) == len(tokens)

    def test_an_event_without_items_gets_links_without_source_or_item(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "DIGEST_COMPACT", False)

        html = composed([summarised(ranked_event("empty", []))]).html

        found = links(html, "/feedback")
        assert len(found) == 3
        assert all("source" not in link and "item" not in link for link in found)

        assert feedback_token.verify(
            SECRET,
            found[0]["token"],
            now=NOW,
            scope=feedback_token.feedback_scope(
                "more_like_this", "evt-empty", None, None
            ),
        ) == feedback_token.FeedbackClaims(digest_id=DIGEST_ID, expires_at=EXPIRES)
