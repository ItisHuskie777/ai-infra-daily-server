"""The digest email: hostile text and addresses, the links of one reader, and the
promise that equal inputs give equal bytes, which a retried batch depends on."""

import hashlib
import re
import unicodedata
from datetime import UTC
from datetime import datetime
from html import unescape

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app import keys
from app import links
from app.keys import KeyPurpose
from app.links import ActionClaims
from app.models import DigestSection
from app.models import FeedbackSignal
from app.models import Language
from app.models import QuizQuestion
from app.pipeline import render
from app.pipeline.quiz import Quiz
from app.pipeline.quiz import QuizOption
from app.pipeline.render import EmailContent
from app.pipeline.render import EmailEntry
from app.pipeline.render import EntryContent
from app.pipeline.render import EntryTake
from app.pipeline.render import RenderedEmail
from app.result import is_error
from tests.instrumentation import accessibility

RING = keys.keyring(["test-golden-secret-0123456789"], KeyPurpose.LINK)
NOW = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
EXPIRY = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)
BASE = "https://digest.example.org"
ENTRY = EntryContent(
    headline="A lab released a model",
    summary="It is faster than the last one.",
    language=Language.EN,
    url="https://lab.example.org/post",
    day_count=3,
    takes=(
        EntryTake(
            quote="It is fast.",
            language=Language.EN,
            author="A. Reader",
            url="https://forum.example.org/1",
            stance="in favour",
        ),
    ),
    feedback=(FeedbackSignal.MORE_LIKE_THIS, FeedbackSignal.MUTE_SOURCE),
)
QUIZ = Quiz(
    question=QuizQuestion.LENGTH,
    prompt="How was the length?",
    options=(
        QuizOption(answer="less", label="Too long"),
        QuizOption(answer="more", label="Too short"),
    ),
)


def entry(content: EntryContent = ENTRY, *, name: str = "event-1") -> EmailEntry:
    return EmailEntry(
        event_id=name,
        source_id="source-1",
        section=DigestSection.MODELS,
        fragment=render.render_entry_fragment(content),
    )


def rendered(
    *entries: EmailEntry,
    subject: str = "AI Infra Daily, 2 November 2026",
    quizzes: tuple[Quiz, ...] = (QUIZ,),
) -> RenderedEmail:
    return render.render_email(
        EmailContent(
            user_id="user-1",
            delivery_id="user-1:2026-11-02",
            local_date="2026-11-02",
            subject=subject,
            entries=entries,
            quizzes=quizzes,
        ),
        key=RING[0],
        links_expire_at=EXPIRY,
        public_base_url=BASE,
        company_address="Example Company, 1 Example Street",
    )


def changed(**fields: object) -> EntryContent:
    return ENTRY.model_copy(update=fields)


def claims_of(part: str, purpose: links.ActionPurpose) -> list[ActionClaims]:
    found: list[ActionClaims] = []

    for token in re.findall(rf"{BASE}/{purpose}\?token=([\w.-]+)", part):
        verified = links.verify_action(RING, token, purpose=purpose, now=NOW)
        assert not is_error(verified)
        found.append(verified)

    return found


class TestFragment:
    def test_the_text_part_of_an_entry_is_the_recorded_one(self) -> None:
        assert render.render_entry_fragment(ENTRY).text == "\n".join(
            [
                "Day 3 of this story",
                "A lab released a model (lab.example.org)",
                "https://lab.example.org/post",
                "It is faster than the last one.",
                "Different takes",
                "\u201cIt is fast.\u201d",
                "A. Reader: in favour",
                "https://forum.example.org/1",
                "Feedback: more like this",
                "aid-link:more_like_this",
                "Feedback: mute source",
                "aid-link:mute_source",
            ]
        )

    def test_the_domain_stands_beside_the_headline_link(self) -> None:
        html = render.render_entry_fragment(ENTRY).html

        assert re.search(
            r'<a href="https://lab\.example\.org/post"[^>]*>A lab released a model</a> '
            r"<span[^>]*>\(lab\.example\.org\)</span>",
            html,
        )

    @pytest.mark.parametrize(
        "url",
        [
            "javascript:alert(1)",
            "data:text/html,x",
            "aid-link:more_like_this",
            "ftp://example.org/x",
            "//example.org/x",
            "https://",
            "https://[::1",
            "https://bank.example@evil.example/",
            "https://example.org/a b",
            "https://example.org/\u202egpj.exe",
            "java\nscript:alert(1)",
            "",
        ],
    )
    def test_an_address_that_is_not_plain_http_is_never_a_link(self, url: str) -> None:
        take = ENTRY.takes[0].model_copy(update={"url": url})
        content = changed(url=url, takes=(take,), feedback=())

        fragment = render.render_entry_fragment(content)

        assert render.web_link(url) is None
        assert "href" not in fragment.html
        assert ENTRY.headline in fragment.html
        assert "://" not in fragment.text

    @pytest.mark.parametrize(
        ("url", "domain"),
        [
            ("http://EXAMPLE.org/x", "example.org"),
            ("https://example.org:8443/x", "example.org:8443"),
            # The Cyrillic letter that looks like a Latin a.
            ("https://\u0430pple.example/", "xn--pple-43d.example"),
        ],
    )
    def test_the_domain_is_shown_in_a_form_that_cannot_imitate_another(
        self, url: str, domain: str
    ) -> None:
        link = render.web_link(url)

        assert link is not None
        assert (link.url, link.domain) == (url, domain)

    def test_markup_in_copied_text_stays_text(self) -> None:
        hostile = '<script>alert("x")</script>" onclick="x'

        fragment = render.render_entry_fragment(
            changed(headline=hostile, summary=hostile)
        )

        assert "<script" not in fragment.html
        assert '" onclick' not in fragment.html
        assert unescape(fragment.html).count(hostile) == 2

    def test_copied_text_cannot_spell_a_placeholder(self) -> None:
        spelled = "aid-link:more_like_this"

        content = changed(
            headline=f'x\n{spelled}\nhref="{spelled}"',
            summary=spelled,
            feedback=(),
        )

        email = rendered(entry(content), quizzes=())

        assert claims_of(email.html, "feedback") == []
        assert claims_of(email.text, "feedback") == []


class TestEmail:
    @pytest.mark.parametrize("part", ["html", "text"])
    def test_each_link_does_one_thing_for_this_reader_and_delivery(
        self, part: str
    ) -> None:
        body = getattr(rendered(entry()), part)
        feedback = claims_of(body, "feedback")
        quiz = claims_of(body, "quiz")

        assert [links.split_scope(claims.scope) for claims in feedback] == [
            ("more_like_this", "event-1", "source-1"),
            ("mute_source", "event-1", "source-1"),
        ]

        assert [links.split_scope(claims.scope) for claims in quiz] == [
            ("length", "less"),
            ("length", "more"),
        ]

        assert {
            (claims.user_id, claims.delivery_id, claims.expires_at)
            for claims in (*feedback, *quiz)
        } == {("user-1", "user-1:2026-11-02", EXPIRY)}

        assert "aid-link" not in body

    def test_a_message_cut_before_its_end_still_shows_how_to_unsubscribe(self) -> None:
        html = rendered(entry()).html

        assert f"{BASE}/unsubscribe?token=" in html[: html.index("<h2")]

    def test_the_headers_let_the_mail_client_unsubscribe_with_one_post(self) -> None:
        email = rendered(entry())
        headers = dict(email.headers)
        address = headers["List-Unsubscribe"].removeprefix("<").removesuffix(">")
        token = address.removeprefix(f"{BASE}/unsubscribe?token=")

        assert list(headers) == ["List-Unsubscribe", "List-Unsubscribe-Post"]
        assert headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
        assert links.verify_unsubscribe(RING, token) == "user-1"
        assert address in email.html
        assert address in email.text

    @pytest.mark.parametrize("part", ["html", "text"])
    def test_the_foot_has_the_preferences_and_the_company_address(
        self, part: str
    ) -> None:
        body = getattr(rendered(), part)

        assert f"{BASE}/preferences" in body
        assert "Example Company, 1 Example Street" in body
        assert "Nothing new since the last email." in body

    def test_entries_are_grouped_by_section_in_the_order_given(self) -> None:
        other = entry(changed(headline="Third"), name="e3").model_copy(
            update={"section": DigestSection.OTHER}
        )

        email = rendered(
            other,
            entry(changed(headline="First"), name="e1"),
            entry(changed(headline="Second"), name="e2"),
        )

        for body in (email.html, email.text):
            positions = [body.index(word) for word in ("First", "Second", "Third")]
            assert positions == sorted(positions)

        assert "3 stories" in email.text

    @pytest.mark.parametrize("quizzes", [(), (QUIZ,)])
    def test_the_email_can_be_read_by_everyone(self, quizzes: tuple[Quiz, ...]) -> None:
        html = rendered(entry(), quizzes=quizzes).html

        assert accessibility.problems(html) == []


class TestDeterminism:
    def test_equal_inputs_give_equal_bytes(self) -> None:
        assert rendered(entry()) == rendered(entry())

    def test_the_output_of_this_render_version_is_the_recorded_one(self) -> None:
        """When this fails, raise RENDER_VERSION: a delivery built before a deployment
        must not be sent with other bytes under the same key."""

        email = rendered(entry())
        digest = hashlib.sha256(email.model_dump_json().encode()).hexdigest()

        assert render.RENDER_VERSION == 2

        assert digest == (
            "d8068d19c3ec1c9685a893401a7bd4f05feb82d0c977105f37aa30ac96650df4"
        )


class TestSubject:
    def test_the_lead_headline_follows_the_date(self) -> None:
        assert render.subject_for("2026-11-02", None) == (
            "AI Infra Daily, 2 November 2026"
        )

        assert render.subject_for("2026-11-02", "A  lab\r\nBcc: x") == (
            "AI Infra Daily, 2 November 2026: A lab Bcc: x"
        )

    def test_a_long_subject_is_cut_at_150_characters(self) -> None:
        exact = "x" * 150

        assert rendered(subject=exact).subject == exact
        assert rendered(subject=exact + "x").subject == "x" * 149 + "\u2026"

    @given(st.text(max_size=200))
    def test_no_subject_has_a_control_or_bidirectional_character(
        self, text: str
    ) -> None:
        subject = rendered(subject=text).subject

        assert not any(
            unicodedata.category(character)[0] == "C"
            for character in subject
            if character not in "\u200c\u200d"
        )

        assert "\n" not in subject
        assert render.clean_line(subject) == subject
        assert len(subject) <= 150
