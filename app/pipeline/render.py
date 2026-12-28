# NOTE: The email of a digest, in two steps that never meet a model or a database.
#
# The part of a story is made once for all readers of an edition, for each place and
# language it is asked for in. Where a link of one reader goes it has a control
# character, which neither cleaned text nor an address can hold. `render_email` runs for
# each delivery: it joins the parts, signs the links and writes them into those places.
#
# Equal inputs give equal bytes. A retried batch depends on that, so nothing here reads
# a clock, a setting or a random number. A change that alters the output has to raise
# `RENDER_VERSION`, which a delivery keeps from its first rendering.

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date as date_type
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit

from jinja2 import Environment
from jinja2 import FileSystemLoader

from app import links
from app import texts
from app.keys import DerivedKey
from app.links import FeedbackClaims
from app.links import QuizClaims
from app.models import DigestSection
from app.models import EntryView
from app.models import FeedbackSignal
from app.models import Language
from app.models import Model
from app.models import QuizQuestion
from app.models import ReaderLanguage
from app.models import StoryTier
from app.models import TakeView
from app.models import Topic
from app.pipeline.quiz import Quiz
from app.texts import Texts

RENDER_VERSION = 4
DIGEST_NAME = "AI Infra Daily"
ENVIRONMENT = Environment(
    loader=FileSystemLoader(Path(__file__).resolve().parents[2] / "templates"),
    autoescape=True,
    trim_blocks=True,
    lstrip_blocks=True,
    auto_reload=False,
)
# Gmail shows the first 102 kB of a message and hides the rest, with the link to
# unsubscribe, behind another one.
MAX_HTML_BYTES = 95_000
# More than the HTML has around its stories, without the addresses of the service and
# of the company.
_ENVELOPE_BYTES = 12_000
_LINKS_IN_ENVELOPE = 12
_MAX_SUBJECT_LENGTH = 150
SUBJECT_PREFIX = f"{DIGEST_NAME}: "
_PREHEADER_STORIES = 2
_WEB_SCHEMES = frozenset({"http", "https"})
_HOST = re.compile(r"[a-z0-9]([a-z0-9._-]*[a-z0-9])?")
# The joiners inside emoji and some scripts. They are format characters, like the
# bidirectional marks that are removed, but cannot reorder text.
_KEPT_FORMAT_CHARACTERS = frozenset("\u200c\u200d")
_MORE_PLACE = "\x01"
_LESS_PLACE = "\x02"
_READER_PLACES = re.compile(f"[{_MORE_PLACE}{_LESS_PLACE}]")
_CHINESE = re.compile(r"[\u4e00-\u9fff]")
# 240 English words or 400 Chinese characters in a minute.
_MS_PER_WORD = 250
_MS_PER_CHARACTER = 150
_MS_PER_MINUTE = 60_000


class WebLink(Model):
    url: str
    domain: str


class _Place(StrEnum):
    # The first story, whose headline is the subject.
    LEAD = "lead"
    TOP = "top"
    BRIEF = "brief"


@dataclass(frozen=True, slots=True)
class _Part:
    """One story. The links of a reader go between the pieces: first the one for more
    like it, then the one for less."""

    html: tuple[str, ...]
    text: tuple[str, ...]
    html_bytes: int
    reading_ms: int


class EmailEntry:
    """One story of an edition. `view` MUST be clean: here it is only escaped."""

    __slots__ = ("_parts", "event_id", "section", "source_tag", "view")

    def __init__(
        self,
        *,
        event_id: str,
        source_id: str | None,
        section: DigestSection,
        view: EntryView,
    ) -> None:
        self.event_id = event_id
        self.section = section
        self.source_tag = "" if source_id is None else links.source_tag(source_id)
        self.view = view
        self._parts: dict[tuple[_Place, ReaderLanguage], _Part] = {}

    def part(self, place: _Place, language: ReaderLanguage) -> _Part:
        made = self._parts.get((place, language))

        if made is None:
            made = _part(self.view, place, texts.texts_in(language))
            self._parts[place, language] = made

        return made


@dataclass(frozen=True, slots=True, kw_only=True)
class EmailContent:
    """What a delivery pins when it is built. `entries` are in the order of the email:
    those at the top, then those in brief."""

    user_id: str
    local_date: str
    subject: str
    language: ReaderLanguage
    entries: tuple[tuple[EmailEntry, StoryTier], ...]
    quizzes: tuple[Quiz, ...] = ()


class RenderedEmail(Model):
    subject: str
    html: str
    text: str
    headers: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class _AnswerView:
    label: str
    url: str


@dataclass(frozen=True, slots=True)
class _QuizView:
    prompt: str
    answers: tuple[_AnswerView, ...]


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

    return " ".join(kept.split())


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


def subject_for(
    local_date: str,
    lead_headline: str | None,
    language: ReaderLanguage = ReaderLanguage.EN,
) -> str:
    """The headline of the first story, after the name of the digest. Anybody can have
    a headline published, and one alone in an inbox ("Your password expires today")
    reads like a warning to the reader."""

    line = clean_line(
        f"{DIGEST_NAME}, {texts.long_date(local_date, language)}"
        if not lead_headline
        else SUBJECT_PREFIX + lead_headline
    )

    if len(line) <= _MAX_SUBJECT_LENGTH:
        return line

    return line[: _MAX_SUBJECT_LENGTH - 1].rstrip() + "\u2026"


def _reading_ms(text: str, language: Language) -> int:
    if language is Language.ZH:
        return len(_CHINESE.findall(text)) * _MS_PER_CHARACTER

    return len(text.split()) * _MS_PER_WORD


def _day_badge(view: EntryView, wording: Texts) -> str:
    if view.day_number == 1:
        return ""

    return wording.digest.day_badge.format(day=view.day_number)


def _stance(take: TakeView, wording: Texts) -> str:
    """A model labels each take with a word or two of English. In another language a
    label without a translation is left out."""

    if wording.language is ReaderLanguage.EN:
        return take.stance

    return wording.digest.stances.get(take.stance.lower(), "")


def _part_text(view: EntryView, place: _Place, wording: Texts) -> str:
    said = wording.digest

    details = ", ".join(
        detail for detail in (view.domain, _day_badge(view, wording)) if detail
    )

    lines = [view.title, *([details] if details else [])]

    if view.url is not None:
        lines.append(view.url)

    if place is _Place.BRIEF:
        return "\n".join(lines)

    lines.append(view.summary)

    if view.takes:
        lines.append(said.takes)

    for take in view.takes:
        author = take.author or said.unattributed
        stance = _stance(take, wording)
        source = f"{author}: {stance}" if stance else author
        lines.extend([f"\u201c{take.quote}\u201d", source, take.url])

    lines.extend([f"{said.more}: {_MORE_PLACE}", f"{said.less}: {_LESS_PLACE}"])

    return "\n".join(lines)


def _part(view: EntryView, place: _Place, wording: Texts) -> _Part:
    name = "brief" if place is _Place.BRIEF else "story"

    html = (
        ENVIRONMENT.get_template(f"{name}.html.j2")
        .render(
            story=view,
            is_lead=place is _Place.LEAD,
            day_badge=_day_badge(view, wording),
            stance_of=lambda take: _stance(take, wording),
            said=wording.digest,
            more_url=_MORE_PLACE,
            less_url=_LESS_PLACE,
        )
        .strip()
    )

    read = view.title if place is _Place.BRIEF else f"{view.title} {view.summary}"

    return _Part(
        html=tuple(_READER_PLACES.split(html)),
        text=tuple(_READER_PLACES.split(_part_text(view, place, wording))),
        html_bytes=len(html.encode()),
        reading_ms=_reading_ms(read, view.language),
    )


def _place(index: int, tier: StoryTier) -> _Place:
    if tier is StoryTier.BRIEF:
        return _Place.BRIEF

    return _Place.LEAD if index == 0 else _Place.TOP


def _link_bytes(public_base_url: str) -> int:
    return len(public_base_url.encode()) + links.MAX_FEEDBACK_LINK_LENGTH


def story_bytes(
    entry: EmailEntry,
    tier: StoryTier,
    *,
    is_lead: bool,
    language: ReaderLanguage,
    public_base_url: str,
) -> int:
    """The most one story can take of the HTML, known before its links are signed."""

    part = entry.part(_place(0 if is_lead else 1, tier), language)

    return part.html_bytes + (len(part.html) - 1) * _link_bytes(public_base_url) + 1


def envelope_bytes(*, public_base_url: str, company_address: str) -> int:
    """The most everything but the stories can take of the HTML."""

    # NOTE: An escaped character takes up to five, and an address is shown as text.
    return (
        _ENVELOPE_BYTES
        + _LINKS_IN_ENVELOPE * _link_bytes(public_base_url)
        + 5 * len(company_address.encode())
    )


class _Links:
    """Signs the links of one email."""

    __slots__ = (
        "_base_url",
        "_expires_at",
        "_key",
        "_language",
        "_local_date",
        "_user_id",
    )

    def __init__(
        self,
        content: EmailContent,
        *,
        key: DerivedKey,
        expires_at: datetime,
        base_url: str,
    ) -> None:
        self._user_id = content.user_id
        self._local_date = date_type.fromisoformat(content.local_date)
        self._language = content.language
        self._key = key
        self._expires_at = expires_at
        self._base_url = base_url

    def feedback(self, signal: FeedbackSignal, entry: EmailEntry) -> str:
        token = links.sign_action(
            self._key,
            FeedbackClaims(
                user_id=self._user_id,
                local_date=self._local_date,
                expires_at=self._expires_at,
                signal=signal,
                event_id=entry.event_id,
                source_tag=entry.source_tag,
            ),
        )

        return self._url("feedback", token)

    def quiz(self, question: QuizQuestion, answer: str) -> str:
        token = links.sign_action(
            self._key,
            QuizClaims(
                user_id=self._user_id,
                local_date=self._local_date,
                expires_at=self._expires_at,
                question=question,
                answer=answer,
            ),
        )

        return self._url("quiz", token)

    def unsubscribe(self) -> str:
        token = links.sign_unsubscribe(self._key, self._user_id)

        return self._url("unsubscribe", token)

    def preferences(self) -> str:
        return f"{self._base_url}/preferences"

    def _url(self, page: str, token: str) -> str:
        return (
            f"{self._base_url}/{page}?token="
            f"{links.with_language(token, self._language)}"
        )


def _filled(pieces: Sequence[str], reader_links: Sequence[str]) -> str:
    """Such a link has no character that HTML escapes: a token is base64url,
    and after it come a dot and a language."""

    if len(pieces) == 1:
        return pieces[0]

    before, between, after = pieces
    more, less = reader_links

    return f"{before}{more}{between}{less}{after}"


def _answer_label(question: QuizQuestion, answer: str, wording: Texts) -> str:
    if question is QuizQuestion.LENGTH:
        return wording.lengths[answer]

    return wording.topics[Topic(answer)]


def _quiz_view(quiz: Quiz, signer: _Links, wording: Texts) -> _QuizView:
    return _QuizView(
        prompt=wording.questions[quiz.question],
        answers=tuple(
            _AnswerView(
                label=_answer_label(quiz.question, answer, wording),
                url=signer.quiz(quiz.question, answer),
            )
            for answer in quiz.answers
        ),
    )


def _counts(top: int, brief: int, reading_ms: int, wording: Texts) -> str:
    said = wording.digest
    minutes = max(1, round(reading_ms / _MS_PER_MINUTE))

    counts = [
        said.top_count_one if top == 1 else said.top_count.format(count=top),
        *([said.brief_count.format(count=brief)] if brief > 0 else []),
        said.minutes.format(count=minutes),
    ]

    return said.count_joiner.join(counts)


def _text_heading(title: str) -> str:
    return f"{title}\n{'-' * len(title)}"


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

    wording = texts.texts_in(content.language)
    said = wording.digest
    address = clean_line(company_address)
    unsubscribe_url = signer.unsubscribe()
    preferences_url = signer.preferences()
    date = texts.long_date(content.local_date, content.language)
    top_html: list[str] = []
    top_text: list[str] = []
    brief_html: dict[DigestSection, list[str]] = {}
    brief_text: dict[DigestSection, list[str]] = {}
    reading_ms = 0

    for index, (entry, tier) in enumerate(content.entries):
        part = entry.part(_place(index, tier), content.language)
        reading_ms += part.reading_ms

        if tier is StoryTier.BRIEF:
            brief_html.setdefault(entry.section, []).append(part.html[0])
            brief_text.setdefault(entry.section, []).append(part.text[0])

            continue

        # Signed once for both parts: signing takes most of the time of an email.
        reader_links = (
            signer.feedback(FeedbackSignal.MORE_LIKE_THIS, entry),
            signer.feedback(FeedbackSignal.LESS_LIKE_THIS, entry),
        )

        top_html.append(_filled(part.html, reader_links))
        top_text.append(_filled(part.text, reader_links))

    counts = _counts(
        len(top_html), len(content.entries) - len(top_html), reading_ms, wording
    )

    # The brief stories come section by section.
    sections = list(brief_html)
    quizzes = [_quiz_view(quiz, signer, wording) for quiz in content.quizzes]
    why = said.why.format(name=DIGEST_NAME)

    html = ENVIRONMENT.get_template("digest.html.j2").render(
        digest_name=DIGEST_NAME,
        language=content.language.value,
        said=said,
        subject=content.subject,
        preheader=[
            entry.view for entry, _ in content.entries[1 : 1 + _PREHEADER_STORIES]
        ],
        date=date,
        counts=counts,
        top=top_html,
        brief=[
            (wording.sections[section], brief_html[section]) for section in sections
        ],
        quizzes=quizzes,
        why=why,
        preferences_url=preferences_url,
        unsubscribe_url=unsubscribe_url,
        company_address=address,
    )

    blocks = [f"{DIGEST_NAME}\n{date}, {counts}"]

    if top_text:
        blocks.extend([_text_heading(said.top), *top_text])
    elif not sections:
        blocks.append(said.empty)

    if sections:
        blocks.append(_text_heading(said.brief))

    for section in sections:
        blocks.extend([wording.sections[section], *brief_text[section]])

    if quizzes:
        blocks.append(_text_heading(said.quiz))

    blocks.extend(
        "\n".join([quiz.prompt, *(f"- {one.label}: {one.url}" for one in quiz.answers)])
        for quiz in quizzes
    )

    blocks.append(
        f"{why}\n{said.preferences}: {preferences_url}\n"
        f"{said.unsubscribe}: {unsubscribe_url}\n{address}"
    )

    return RenderedEmail(
        subject=content.subject,
        html=html,
        text="\n\n".join(blocks) + "\n",
        headers=(
            ("List-Unsubscribe", f"<{unsubscribe_url}>"),
            # RFC 8058: the mail client unsubscribes with one POST, without a page.
            ("List-Unsubscribe-Post", "List-Unsubscribe=One-Click"),
        ),
    )
