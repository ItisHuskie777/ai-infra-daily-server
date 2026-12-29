"""The digest email: hostile text and addresses, the links of one reader, its length,
and the promise that equal inputs give equal bytes, which a retried batch depends on."""

import hashlib
import re
from datetime import UTC
from datetime import date as date_type
from datetime import datetime
from html import unescape

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app import keys
from app import links
from app.keys import KeyPurpose
from app.links import FeedbackClaims
from app.links import QuizClaims
from app.models import DigestSection
from app.models import EntryView
from app.models import FeedbackSignal
from app.models import Language
from app.models import QuizQuestion
from app.models import ReaderLanguage
from app.models import StoryTier
from app.models import TakeView
from app.pipeline import render
from app.pipeline.quiz import Quiz
from app.pipeline.render import EmailContent
from app.pipeline.render import EmailEntry
from app.pipeline.render import RenderedEmail
from app.result import is_error

RING = keys.keyring(["test-golden-secret-0123456789"], KeyPurpose.LINK)
NOW = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
EXPIRY = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)
BASE = "https://digest.example.org"
COMPANY = "Example Company, 1 Example Street"
VIEW = EntryView(
    title="A lab released a model",
    summary="It is faster than the last one.",
    language=Language.EN,
    url="https://lab.example.org/post",
    domain="lab.example.org",
    day_number=3,
    takes=(
        TakeView(
            quote="It is fast.",
            language=Language.EN,
            author="A. Reader",
            url="https://forum.example.org/1",
            stance="in favour",
        ),
    ),
)
QUIZZES = (
    Quiz(question=QuizQuestion.TOPICS, answers=("agents", "models")),
    Quiz(question=QuizQuestion.LENGTH, answers=("less", "same", "more")),
)


def entry(
    view: EntryView = VIEW,
    *,
    name: str = "event-1",
    section: DigestSection = DigestSection.MODELS,
) -> EmailEntry:
    return EmailEntry(event_id=name, source_id="source-1", section=section, view=view)


def rendered(
    *top: EmailEntry,
    brief: tuple[EmailEntry, ...] = (),
    quizzes: tuple[Quiz, ...] = QUIZZES,
    language: ReaderLanguage = ReaderLanguage.EN,
) -> RenderedEmail:
    return render.render_email(
        EmailContent(
            user_id="user-1",
            local_date="2026-11-02",
            subject="A subject",
            language=language,
            entries=(
                *((one, StoryTier.TOP) for one in top),
                *((one, StoryTier.BRIEF) for one in brief),
            ),
            quizzes=quizzes,
        ),
        key=RING[0],
        links_expire_at=EXPIRY,
        public_base_url=BASE,
        company_address=COMPANY,
    )


def changed(**fields: object) -> EntryView:
    return VIEW.model_copy(update=fields)


def claims_of[C: (FeedbackClaims, QuizClaims)](part: str, kind: type[C]) -> list[C]:
    path = "feedback" if kind is FeedbackClaims else "quiz"
    found: list[C] = []

    for token in re.findall(rf"{BASE}/{path}\?token=([\w-]+)\.(?:en|zh)", part):
        verified = links.verify_action(RING, token, kind=kind, now=NOW)
        assert not is_error(verified)
        found.append(verified)

    return found


class TestStories:
    def test_the_text_part_is_the_recorded_one(self) -> None:
        email = rendered(entry(), brief=(entry(name="event-2"),), quizzes=())
        text = re.sub(r"token=[\w.-]+", "token=T", email.text)

        assert text.splitlines() == [
            "AI Infra Daily",
            "Monday, 2 November, 1 story, 1 in brief, 1 min",
            "",
            "Top stories",
            "-----------",
            "",
            "A lab released a model",
            "lab.example.org, Day 3",
            "https://lab.example.org/post",
            "It is faster than the last one.",
            "Different takes",
            "\u201cIt is fast.\u201d",
            "A. Reader: in favour",
            "https://forum.example.org/1",
            "More like this: https://digest.example.org/feedback?token=T",
            "Less like this: https://digest.example.org/feedback?token=T",
            "",
            "In brief",
            "--------",
            "",
            "Models and releases",
            "",
            "A lab released a model",
            "lab.example.org, Day 3",
            "https://lab.example.org/post",
            "",
            "You signed up for AI Infra Daily.",
            "Change preferences: https://digest.example.org/preferences",
            "Unsubscribe: https://digest.example.org/unsubscribe?token=T",
            COMPANY,
        ]

    def test_the_first_story_is_the_largest_and_brief_ones_have_no_summary(
        self,
    ) -> None:
        html = rendered(
            entry(changed(title="First")),
            entry(changed(title="Second")),
            brief=(entry(changed(title="Third", summary="Unseen")),),
        ).html

        sizes = re.findall(r"font-size:(\d+)px[^>]*><a[^>]*>(First|Second)<", html)
        assert sizes == [("22", "First"), ("17", "Second")]
        assert "Third" in html
        assert "Unseen" not in html

    def test_brief_stories_are_grouped_by_section_in_the_order_given(self) -> None:
        email = rendered(
            entry(changed(title="Lead")),
            brief=(
                entry(changed(title="One"), section=DigestSection.MODELS),
                entry(changed(title="Two"), section=DigestSection.MODELS),
                entry(changed(title="Last"), section=DigestSection.OTHER),
            ),
        )

        for body in (email.html, email.text):
            order = [body.rindex(word) for word in ("One", "Two", "Other", "Last")]
            assert order == sorted(order)

    def test_markup_in_copied_text_stays_text(self) -> None:
        hostile = '<script>alert("x")</script>" onclick="x'
        view = changed(title=hostile, summary=hostile, day_number=1)

        html = rendered(entry(view), brief=(entry(view),), quizzes=()).html

        assert "<script" not in html
        assert '" onclick' not in html
        # The second one also stands in the preview line.
        assert unescape(html).count(hostile) == 4

    def test_no_story_without_an_address_has_a_link_of_its_own(self) -> None:
        view = changed(url=None, domain=None, takes=())
        html = rendered(entry(view), brief=(entry(view),), quizzes=()).html

        assert re.findall(r'href="([^"?]+)', html) == [
            f"{BASE}/feedback",
            f"{BASE}/feedback",
            f"{BASE}/preferences",
            f"{BASE}/unsubscribe",
        ]


class TestWebLink:
    @pytest.mark.parametrize(
        "url",
        [
            "javascript:alert(1)",
            "data:text/html,x",
            "ftp://example.org/x",
            "//example.org/x",
            "https://",
            "https://[::1",
            "https://bank.example@evil.example/",
            "https://example.org/a b",
            "https://example.org/\u202egpj.exe",
            "https://example.org/\x01",
            "java\nscript:alert(1)",
            "",
        ],
    )
    def test_an_address_that_is_not_plain_http_is_never_a_link(self, url: str) -> None:
        assert render.web_link(url) is None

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


class TestEmail:
    @pytest.mark.parametrize("part", ["html", "text"])
    def test_each_link_does_one_thing_for_this_reader_and_delivery(
        self, part: str
    ) -> None:
        body = getattr(rendered(entry()), part)
        feedback = claims_of(body, FeedbackClaims)
        quiz = claims_of(body, QuizClaims)

        assert [(one.signal, one.event_id, one.source_tag) for one in feedback] == [
            (signal, "event-1", links.source_tag("source-1"))
            for signal in (FeedbackSignal.MORE_LIKE_THIS, FeedbackSignal.LESS_LIKE_THIS)
        ]

        assert [(one.question, one.answer) for one in quiz] == [
            (asked.question, answer) for asked in QUIZZES for answer in asked.answers
        ]

        assert {
            (one.user_id, one.local_date, one.expires_at) for one in (*feedback, *quiz)
        } == {("user-1", date_type(2026, 11, 2), EXPIRY)}

    def test_each_link_is_signed_once_for_both_parts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        signed: list[object] = []
        original = links.sign_action

        def counting(*given: object) -> str:
            signed.append(given[1])

            return original(*given)  # type: ignore[arg-type]  # Passed on as they came.

        monkeypatch.setattr(links, "sign_action", counting)
        email = rendered(entry(), entry(name="event-2"))

        assert len(signed) == 2 * 2 + 5
        assert len(claims_of(email.text, FeedbackClaims)) == 4

    def test_the_headers_let_the_mail_client_unsubscribe_with_one_post(self) -> None:
        email = rendered(entry())
        headers = dict(email.headers)
        address = headers["List-Unsubscribe"].removeprefix("<").removesuffix(">")

        token, language = links.split_language(
            address.removeprefix(f"{BASE}/unsubscribe?token=")
        )

        assert list(headers) == ["List-Unsubscribe", "List-Unsubscribe-Post"]
        assert headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
        assert links.verify_unsubscribe(RING, token) == "user-1"
        assert language is ReaderLanguage.EN
        assert address in email.html
        assert address in email.text

    @pytest.mark.parametrize("part", ["html", "text"])
    def test_the_foot_has_the_preferences_and_the_company_address(
        self, part: str
    ) -> None:
        body = getattr(rendered(), part)

        assert f"{BASE}/preferences" in body
        assert COMPANY in body
        assert "Nothing new since the last email." in body

    def test_classic_outlook_gets_a_table_of_the_same_width(self) -> None:
        html = rendered(entry()).html
        opened = html.index('<!--[if mso]><table role="presentation" align="center"')

        assert 'width="600"' in html[opened : opened + 120]
        assert html.index("<!--[if mso]></td></tr></table>") > opened

    def test_a_chinese_reader_gets_everything_but_the_stories_in_chinese(self) -> None:
        email = rendered(entry(), brief=(entry(name="b"),), language=ReaderLanguage.ZH)

        assert '<html lang="zh">' in email.html
        assert "11\u67082\u65e5 \u661f\u671f\u4e00" in email.text
        assert VIEW.title in email.text

        for word in ("Top stories", "In brief", "More like", "Unsubscribe", "Day 3"):
            assert word not in email.html + email.text

    def test_a_label_of_a_take_is_in_the_language_of_the_email(self) -> None:
        """Without a translation there is no label."""

        takes = [
            VIEW.takes[0].model_copy(update={"stance": stance})
            for stance in ("Sceptical", "over the moon")
        ]

        english, chinese = (
            rendered(entry(changed(takes=tuple(takes))), language=language)
            for language in ReaderLanguage
        )

        for part in (english.html, english.text):
            assert "Sceptical" in part
            assert "over the moon" in part

        for part in (chinese.html, chinese.text):
            assert "\u6000\u7591" in part
            assert "ceptical" not in part
            assert "over the moon" not in part

    def test_the_reading_time_counts_what_is_shown_in_its_language(self) -> None:
        english = changed(title="w", summary="word " * 719, takes=())

        chinese = changed(
            title="\u6a21", summary="\u578b" * 799, language=Language.ZH, takes=()
        )

        assert "1 story, 3 min" in rendered(entry(english)).text
        assert "1 story, 2 min" in rendered(entry(chinese)).text
        assert "1 in brief, 1 min" in rendered(brief=(entry(english),)).text


def _long(index: int) -> EmailEntry:
    """As long as a cleaned story can be, with characters that escape to five."""

    view = changed(
        title="&" * 300,
        summary="'" * 1_500,
        url=f"https://example.org/?{'&' * 1_900}",
        takes=VIEW.takes * 3,
        day_number=99,
    )

    return entry(
        view, name=f"event-{index}", section=list(DigestSection)[index * 7 // 70]
    )


def _usual(index: int) -> EmailEntry:
    view = changed(
        title=f"{index:02} " + "Headline words " * 6,
        summary="A sentence of some length that says what is new. " * 6,
        takes=(),
        day_number=2,
    )

    return entry(
        view, name=f"event-{index}", section=list(DigestSection)[index * 7 // 70]
    )


def _known_before(
    entries: list[tuple[EmailEntry, StoryTier]], language: ReaderLanguage
) -> int:
    stories = sum(
        render.story_bytes(
            one, tier, is_lead=index == 0, language=language, public_base_url=BASE
        )
        for index, (one, tier) in enumerate(entries)
    )

    return stories + render.envelope_bytes(
        public_base_url=BASE, company_address=COMPANY
    )


class TestLength:
    @pytest.mark.parametrize("language", ReaderLanguage)
    @pytest.mark.parametrize("make", [_long, _usual])
    @pytest.mark.parametrize("top", [1, 12, 70])
    def test_the_length_known_before_is_never_less_than_the_real_one(
        self, language: ReaderLanguage, make: object, top: int
    ) -> None:
        assert callable(make)

        entries = [
            (make(index), StoryTier.TOP if index < top else StoryTier.BRIEF)
            for index in range(70)
        ]

        email = rendered(
            *(one for one, tier in entries if tier is StoryTier.TOP),
            brief=tuple(one for one, tier in entries if tier is StoryTier.BRIEF),
            quizzes=(
                Quiz(question=QuizQuestion.TOPICS, answers=_FOUR),
                Quiz(question=QuizQuestion.FEWER_TOPICS, answers=_FOUR),
            ),
            language=language,
        )

        assert len(email.html.encode()) <= _known_before(entries, language)

    @pytest.mark.parametrize("language", ReaderLanguage)
    @pytest.mark.parametrize(("make", "count"), [(_long, 1), (_usual, 70)])
    def test_the_longest_story_and_70_usual_ones_fit(
        self, language: ReaderLanguage, make: object, count: int
    ) -> None:
        assert callable(make)

        size = _known_before(
            [
                (make(index), StoryTier.TOP if index < 12 else StoryTier.BRIEF)
                for index in range(count)
            ],
            language,
        )

        assert size <= render.MAX_HTML_BYTES


_FOUR = ("inference", "hardware", "training", "products")


class TestDeterminism:
    def test_equal_inputs_give_equal_bytes(self) -> None:
        assert rendered(entry()) == rendered(entry())

    def test_the_output_of_this_render_version_is_the_recorded_one(self) -> None:
        """When this fails, raise RENDER_VERSION: a delivery built before a deployment
        must not be sent with other bytes under the same key."""

        digests = [
            hashlib.sha256(
                rendered(entry(), brief=(entry(name="b"),), language=language)
                .model_dump_json()
                .encode()
            ).hexdigest()[:16]
            for language in ReaderLanguage
        ]

        assert render.RENDER_VERSION == 4
        assert digests == ["a5f66283dca1eb07", "0973a42f0f2d44ed"]


class TestSubject:
    def test_it_is_the_headline_or_without_one_the_date(self) -> None:
        """A headline alone could pass for a warning to the reader."""

        for language in ReaderLanguage:
            assert render.subject_for(
                "2026-11-02", "Your password expires\r\nBcc: x", language
            ) == ("AI Infra Daily: Your password expires Bcc: x")

        assert render.subject_for("2026-11-02", None) == (
            "AI Infra Daily, Monday, 2 November"
        )

    def test_a_long_subject_is_cut_at_150_characters(self) -> None:
        exact = "x" * (150 - len(render.SUBJECT_PREFIX))
        subject = render.subject_for("2026-11-02", exact)

        assert (len(subject), subject[-1]) == (150, "x")

        assert render.subject_for("2026-11-02", exact + "x") == (
            subject[:-1] + "\u2026"
        )

    @given(st.text(max_size=200))
    def test_no_subject_has_a_control_or_bidirectional_character(
        self, text: str
    ) -> None:
        subject = render.subject_for("2026-11-02", text)

        assert "\n" not in subject
        assert render.clean_line(subject) == subject
        assert len(subject) <= 150
