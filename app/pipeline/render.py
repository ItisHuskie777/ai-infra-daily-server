# NOTE: The email of a digest, in two steps that never meet a model or a database.
#
# `render_entry_fragment` runs once per entry when an edition is assembled. A link that
# belongs to one reader is left as the placeholder `aid-link:<signal>`, a scheme that
# nothing outside the service opens. `render_email` runs for each delivery: it puts
# fragments into the envelope and a signed link into each placeholder.
#
# Equal inputs give equal bytes. A retried batch depends on that, so nothing here reads
# a clock, a setting or a random number. A change that alters the output has to raise
# `RENDER_VERSION`, which a delivery keeps from its first rendering.

import re
import unicodedata
from collections.abc import Sequence
from datetime import date as date_type
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from jinja2 import Environment
from jinja2 import FileSystemLoader
from pydantic import Field

from app import links
from app.keys import DerivedKey
from app.links import ActionClaims
from app.links import ActionPurpose
from app.models import DigestSection
from app.models import FeedbackSignal
from app.models import Language
from app.models import Model
from app.pipeline.quiz import Quiz

RENDER_VERSION = 2
DIGEST_NAME = "AI Infra Daily"
PLACEHOLDER_SCHEME = "aid-link"
SECTION_TITLES: dict[DigestSection, str] = {
    DigestSection.MODELS: "Models and releases",
    DigestSection.RESEARCH: "Research",
    DigestSection.INFRASTRUCTURE: "Infrastructure",
    DigestSection.AGENTS: "Agents and tools",
    DigestSection.BUSINESS: "Business and products",
    DigestSection.POLICY: "Policy and safety",
    DigestSection.OTHER: "Other",
}
FEEDBACK_LABELS: dict[FeedbackSignal, str] = {
    FeedbackSignal.MORE_LIKE_THIS: "more like this",
    FeedbackSignal.LESS_LIKE_THIS: "less like this",
    FeedbackSignal.MUTE_SOURCE: "mute source",
}
ENVIRONMENT = Environment(
    loader=FileSystemLoader(Path(__file__).resolve().parents[2] / "templates"),
    autoescape=True,
)
_MAX_SUBJECT_LENGTH = 150
_WEB_SCHEMES = frozenset({"http", "https"})
_HOST = re.compile(r"[a-z0-9]([a-z0-9._-]*[a-z0-9])?")
_SIGNALS = "|".join(signal.value for signal in FeedbackSignal)
_HTML_PLACEHOLDER = re.compile(rf'href="{PLACEHOLDER_SCHEME}:({_SIGNALS})"')
_TEXT_PLACEHOLDER = re.compile(rf"^{PLACEHOLDER_SCHEME}:({_SIGNALS})$", re.MULTILINE)
# The joiners inside emoji and some scripts. They are format characters, like the
# bidirectional marks that are removed, but cannot reorder text.
_KEPT_FORMAT_CHARACTERS = frozenset("\u200c\u200d")

_QUIZZES_HEADING = "Shape tomorrow's email"


class WebLink(Model):
    url: str
    domain: str


class EntryTake(Model):
    """A comment quoted word for word. It keeps a language of its own."""

    quote: str
    language: Language
    author: str
    url: str
    stance: str = ""
    stance_language: Language = Language.EN


class EntryContent(Model):
    """One story as every reader sees it. `url` is where the headline points: the
    permalink on the platform for a community post. `feedback` lists the signals to
    leave a placeholder for; each adds a signed link of about 250 characters, and mail
    clients clip a message near 100 kB."""

    headline: str = Field(min_length=1)
    summary: str
    language: Language
    url: str | None
    day_count: int = Field(default=1, ge=1)
    takes: tuple[EntryTake, ...] = ()
    feedback: tuple[FeedbackSignal, ...] = ()


class EntryFragment(Model):
    html: str
    text: str


class EmailEntry(Model):
    event_id: str
    source_id: str | None
    section: DigestSection
    fragment: EntryFragment


class EmailContent(Model):
    """What a delivery pins when it is built. `entries` are in the order of their
    positions; the email groups them by section and keeps that order inside one."""

    user_id: str
    delivery_id: str
    local_date: str
    subject: str
    entries: tuple[EmailEntry, ...]
    quizzes: tuple[Quiz, ...] = ()


class RenderedEmail(Model):
    subject: str
    html: str
    text: str
    headers: tuple[tuple[str, str], ...]


class _TakeView(Model):
    quote: str
    language: str
    author: str
    url: str
    stance: str
    stance_language: str


class _LinkView(Model):
    label: str
    url: str


class _EntryView(Model):
    title: str
    url: str | None
    domain: str | None
    language: str
    day_badge: str | None
    summary: str
    takes: tuple[_TakeView, ...]
    feedback: tuple[_LinkView, ...]


class _QuizView(Model):
    prompt: str
    options: tuple[_LinkView, ...]


class _SectionView(Model):
    title: str
    fragments: tuple[str, ...]


def date_label(date: str) -> str:
    day = date_type.fromisoformat(date)

    return f"{day.day} {day:%B %Y}"


def clean_line(text: str) -> str:
    """One line without control and bidirectional characters. A scraped headline could
    otherwise start a new header line, or show its words in another order."""

    spaced = " ".join(text.split())

    kept = "".join(
        character
        for character in spaced
        if unicodedata.category(character)[0] != "C"
        or character in _KEPT_FORMAT_CHARACTERS
    )

    # NOTE: A line of the text part that is a placeholder becomes a link of the reader,
    # so no copied text may spell one.
    return " ".join(kept.split()).replace(
        f"{PLACEHOLDER_SCHEME}:", f"{PLACEHOLDER_SCHEME} :"
    )


def web_link(url: str) -> WebLink | None:
    """None for everything but a plain http or https address. An address with a user
    name (`https://bank.example@evil.example`) is refused, since it is written to be
    misread. The domain is shown in its ASCII form, which cannot imitate another."""

    if any(unicodedata.category(character)[0] in "CZ" for character in url):
        return None

    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").encode("idna").decode("ascii")
        port = parts.port
    except ValueError:
        # NOTE: urlsplit and the idna codec raise on a malformed address and have no
        # other form; UnicodeError is a ValueError.
        return None

    if (
        parts.scheme not in _WEB_SCHEMES
        or "@" in parts.netloc
        or _HOST.fullmatch(host) is None
    ):
        return None

    return WebLink(url=url, domain=host if port is None else f"{host}:{port}")


def subject_for(local_date: str, lead_headline: str | None) -> str:
    """The lead story's headline goes in the subject, so the inbox shows the news."""

    prefix = f"{DIGEST_NAME}, {date_label(local_date)}"

    if lead_headline is None:
        return prefix

    return _subject(f"{prefix}: {lead_headline}")


def _subject(text: str) -> str:
    line = clean_line(text)

    if len(line) <= _MAX_SUBJECT_LENGTH:
        return line

    return line[: _MAX_SUBJECT_LENGTH - 1].rstrip() + "\u2026"


def _take_views(takes: Sequence[EntryTake]) -> tuple[_TakeView, ...]:
    return tuple(
        _TakeView(
            quote=clean_line(take.quote),
            language=take.language.value,
            author=clean_line(take.author) or "unattributed",
            url=link.url,
            stance=clean_line(take.stance),
            stance_language=take.stance_language.value,
        )
        for take in takes
        if (link := web_link(take.url)) is not None
    )


def _entry_view(entry: EntryContent) -> _EntryView:
    link = None if entry.url is None else web_link(entry.url)

    return _EntryView(
        title=clean_line(entry.headline),
        url=None if link is None else link.url,
        domain=None if link is None else link.domain,
        language=entry.language.value,
        day_badge=(
            f"Day {entry.day_count} of this story" if entry.day_count > 1 else None
        ),
        summary=clean_line(entry.summary),
        takes=_take_views(entry.takes),
        feedback=tuple(
            _LinkView(
                label=FEEDBACK_LABELS[signal],
                url=f"{PLACEHOLDER_SCHEME}:{signal.value}",
            )
            for signal in entry.feedback
        ),
    )


def _entry_text(view: _EntryView) -> str:
    lines: list[str] = []

    if view.day_badge is not None:
        lines.append(view.day_badge)

    if view.url is None:
        lines.append(view.title)
    else:
        lines.extend([f"{view.title} ({view.domain})", view.url])

    lines.append(view.summary)

    if view.takes:
        lines.append("Different takes")

    for take in view.takes:
        source = f"{take.author}: {take.stance}" if take.stance else take.author
        lines.extend([f"\u201c{take.quote}\u201d", source, take.url])

    for link in view.feedback:
        lines.extend([f"Feedback: {link.label}", link.url])

    return "\n".join(lines)


def render_entry_fragment(entry: EntryContent) -> EntryFragment:
    view = _entry_view(entry)
    html = ENVIRONMENT.get_template("entry.html.j2").render(event=view)

    return EntryFragment(html=html.strip(), text=_entry_text(view))


class _Links:
    """Signs the links of one email."""

    __slots__ = ("_base_url", "_content", "_expires_at", "_key")

    def __init__(
        self,
        content: EmailContent,
        *,
        key: DerivedKey,
        expires_at: datetime,
        base_url: str,
    ) -> None:
        self._content = content
        self._key = key
        self._expires_at = expires_at
        self._base_url = base_url

    def _action(self, purpose: ActionPurpose, *scope: str) -> str:
        claims = ActionClaims(
            purpose=purpose,
            user_id=self._content.user_id,
            delivery_id=self._content.delivery_id,
            scope=links.join_scope(*scope),
            expires_at=self._expires_at,
        )

        return (
            f"{self._base_url}/{purpose}?token={links.sign_action(self._key, claims)}"
        )

    def feedback(self, signal: str, entry: EmailEntry) -> str:
        return self._action("feedback", signal, entry.event_id, entry.source_id or "")

    def quiz(self, question: str, answer: str) -> str:
        return self._action("quiz", question, answer)

    def unsubscribe(self) -> str:
        token = links.sign_unsubscribe(self._key, self._content.user_id)

        return f"{self._base_url}/unsubscribe?token={token}"

    def preferences(self) -> str:
        return f"{self._base_url}/preferences"


def _filled(entry: EmailEntry, signer: _Links) -> EntryFragment:
    """The fragment with a link in each placeholder. Such a link has no character that
    HTML escapes: a token is base64url and one dot."""

    return EntryFragment(
        html=_HTML_PLACEHOLDER.sub(
            lambda match: f'href="{signer.feedback(match[1], entry)}"',
            entry.fragment.html,
        ),
        text=_TEXT_PLACEHOLDER.sub(
            lambda match: signer.feedback(match[1], entry), entry.fragment.text
        ),
    )


def _quiz_view(quiz: Quiz, signer: _Links) -> _QuizView:
    return _QuizView(
        prompt=quiz.prompt,
        options=tuple(
            _LinkView(
                label=option.label,
                url=signer.quiz(quiz.question.value, option.answer),
            )
            for option in quiz.options
        ),
    )


def _story_count(count: int) -> str:
    return f"{count} {'story' if count == 1 else 'stories'}"


def _text_heading(title: str) -> str:
    return f"{title}\n{'-' * len(title)}"


def _email_text(
    content: EmailContent,
    sections: Sequence[tuple[str, Sequence[EntryFragment]]],
    quizzes: Sequence[_QuizView],
    *,
    signer: _Links,
    company_address: str,
) -> str:
    links = (
        f"Change your preferences:\n{signer.preferences()}\n"
        f"Unsubscribe:\n{signer.unsubscribe()}"
    )

    blocks = [
        f"{DIGEST_NAME}\n{date_label(content.local_date)}, "
        f"{_story_count(len(content.entries))}",
        links,
    ]

    if not sections:
        blocks.append("Nothing new since the last email.")

    for title, fragments in sections:
        blocks.append(_text_heading(title))
        blocks.extend(fragment.text for fragment in fragments)

    if quizzes:
        blocks.append(_text_heading(_QUIZZES_HEADING))

    for quiz in quizzes:
        lines = [quiz.prompt]

        for option in quiz.options:
            lines.extend([f"- {option.label}", option.url])

        blocks.append("\n".join(lines))

    blocks.append(
        f"You get this email because you signed up for {DIGEST_NAME}.\n"
        f"{links}\n"
        f"{company_address}"
    )

    return "\n\n".join(blocks) + "\n"


def render_email(
    content: EmailContent,
    *,
    key: DerivedKey,
    links_expire_at: datetime,
    public_base_url: str,
    company_address: str,
) -> RenderedEmail:
    """`key` is the link key the delivery is pinned to, and `links_expire_at` comes from
    its due time and not from the clock."""

    signer = _Links(
        content, key=key, expires_at=links_expire_at, base_url=public_base_url
    )

    subject = _subject(content.subject)
    address = clean_line(company_address)

    sections = [
        (
            SECTION_TITLES[section],
            [
                _filled(entry, signer)
                for entry in content.entries
                if entry.section is section
            ],
        )
        for section in DigestSection
        if any(entry.section is section for entry in content.entries)
    ]

    quizzes = [_quiz_view(quiz, signer) for quiz in content.quizzes]

    html = ENVIRONMENT.get_template("email.html.j2").render(
        digest_name=DIGEST_NAME,
        subject=subject,
        date_label=date_label(content.local_date),
        story_count=len(content.entries),
        sections=[
            _SectionView(
                title=title,
                fragments=tuple(fragment.html for fragment in fragments),
            )
            for title, fragments in sections
        ],
        quizzes_heading=_QUIZZES_HEADING,
        quizzes=quizzes,
        preferences_url=signer.preferences(),
        unsubscribe_url=signer.unsubscribe(),
        company_address=address,
    )

    return RenderedEmail(
        subject=subject,
        html=html,
        text=_email_text(
            content, sections, quizzes, signer=signer, company_address=address
        ),
        headers=(
            ("List-Unsubscribe", f"<{signer.unsubscribe()}>"),
            # RFC 8058: the mail client unsubscribes with one POST, without a page.
            ("List-Unsubscribe-Post", "List-Unsubscribe=One-Click"),
        ),
    )
