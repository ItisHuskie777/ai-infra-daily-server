import hashlib
import html
import re
from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import override
from urllib.parse import parse_qsl
from urllib.parse import urlencode
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

import pydantic

from app.models import Comment
from app.models import Engagement
from app.models import ItemKind
from app.models import Language
from app.models import SourceItem
from app.result import OnSuccess
from app.result import ServiceError

_TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "yclid",
        "twclid",
        "igshid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
        "source",
        "_hsenc",
        "_hsmi",
    }
)
_HAN = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
_LATIN = re.compile(r"[A-Za-zÀ-ɏ]")
# Share of letters that must be Han to count as Chinese; mixed posts quote English.
_CHINESE_RATIO = 0.3
_ENGLISH_RATIO = 0.7
_CDATA_START, _CDATA_END = "<![CDATA[", "]]>"
_COMMENT_START, _COMMENT_END = "<!--", "-->"
# What a tag leaves behind: its content goes too, a line break, a space, or nothing.
_DROPPED_ELEMENT = re.compile(r"<(script|style)\b", re.IGNORECASE)
_BLOCK_BREAK = re.compile(
    r"<\s*(br|/p|/div|/li|/h[1-6]|/tr|/blockquote|/pre)\b", re.IGNORECASE
)
# The end of a tag, or the start of a quoted value in it.
_TAG_STOP = re.compile(r""">|=["']""")
_CELL = re.compile(r"<\s*/?(td|th)\b", re.IGNORECASE)
_END_TAGS = {
    name: re.compile(rf"</{name}>", re.IGNORECASE) for name in ("script", "style")
}
_HORIZONTAL_SPACE = re.compile("[ \\t\\u00a0]+")
# Neither column nor prompt holds them: PostgreSQL refuses the first, UTF-8 the second.
_NOT_TEXT = re.compile("[\\x00-\\x08\\x0e-\\x1b\\x7f\\ud800-\\udfff]")
# The most that is kept of each field, and what is read of the markup of one. A field
# above it is the work of an error or of somebody who wants the service to choke on it.
_MAX_MARKUP = 500_000
_MAX_URL = 2_000
_MAX_TITLE = 300
_MAX_NAME = 200
_MAX_TEXT = 10_000
_MAX_COMMENT = 2_000
MAX_COMMENTS = 20
MAX_TAGS = 20
_MAX_TAG = 100
_MAX_COUNT = 1_000_000_000
# Longer than any form of a date.
_MAX_DATE = 100
_TITLE_MAX_LENGTH = 120
_WEB_SCHEMES = frozenset({"http", "https"})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_ARXIV_HOSTS = frozenset({"arxiv.org", "export.arxiv.org"})
# Ids look like 2401.01234, and like cs/0112017 or math.GT/0309136 before April 2007.
_ARXIV_PATH = re.compile(
    r"/(?:abs|pdf|html)/(?P<id>\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})"
    r"(?:v\d+)?(?:\.pdf)?"
)


class NormaliseError(ServiceError):
    INVALID_ITEM = "invalid_item"

    @override
    def service(self) -> str:
        return "sources"


def _is_tracking_param(name: str) -> bool:
    lowered = name.lower()

    return lowered.startswith("utm_") or lowered in _TRACKING_PARAMS


def tidy_url(url: str) -> str:
    """Lower-cases the host, drops the default port, the tracking parameters and the
    fragment, sorts the remaining parameters and strips trailing slashes from the path.
    What it returns can still be asked for. Text that is not an address with a scheme
    and a host is returned trimmed."""

    trimmed = url.strip()

    try:
        parts = urlsplit(trimmed)
        port = parts.port
    except ValueError:
        # NOTE: urlsplit raises on a malformed bracketed host or port; the caller
        # decides what to do with text that is not an address.
        return trimmed

    if parts.scheme == "" or parts.netloc == "":
        return trimmed

    scheme = parts.scheme.lower()
    host = parts.netloc.lower()

    if port is not None and port == _DEFAULT_PORTS.get(scheme):
        host = host.removesuffix(f":{port}")

    kept = sorted(
        (name, value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(name)
    )

    path = parts.path.rstrip("/")

    # NOTE: Stripping a slash can uncover a space the first trim did not reach
    # ("/x /"), and that space another slash.
    while not kept and path != path.rstrip():
        path = path.rstrip().rstrip("/")

    # NOTE: An address with no path and one with "/" are the same page.
    return urlunsplit((scheme, host, path or "/", urlencode(kept), ""))


def _paper(host: str, path: str) -> str | None:
    """The page of a paper on arXiv, for that page, the file and every version."""

    if host not in _ARXIV_HOSTS or (found := _ARXIV_PATH.fullmatch(path)) is None:
        return None

    return f"https://arxiv.org/abs/{found['id']}"


def canonicalise_url(url: str) -> str:
    """One name for a page that has several addresses, so that it always hashes to the
    same item id (FR2.1): `tidy_url`, and in addition no difference between HTTP and
    HTTPS, with and without `www.`, and between the forms of a paper on arXiv. It is a
    name: a few sites do not answer at it."""

    tidied = tidy_url(url)

    try:
        parts = urlsplit(tidied)
    except ValueError:
        return tidied

    if parts.scheme not in _WEB_SCHEMES or parts.netloc == "":
        return tidied

    host = parts.netloc.removesuffix(":443")

    # NOTE: Without a dot in it, what is left is no host: `www.com` is a site.
    while host.startswith("www.") and "." in host.removeprefix("www."):
        host = host.removeprefix("www.")

    paper = _paper(host, parts.path)

    return paper or urlunsplit(("https", host, parts.path, parts.query, ""))


def _is_web_link(url: str) -> bool:
    if len(url) > _MAX_URL or _NOT_TEXT.search(url) is not None:
        return False

    try:
        return urlsplit(url.strip()).scheme.lower() in _WEB_SCHEMES
    except ValueError:
        return False


def item_id_for(canonical_url: str, *, origin: str | None = None) -> str:
    """`origin` is who says that something is at the address. Anybody can name the
    address of an announcement, so what two origins say of it are two items."""

    claim = canonical_url if origin is None else f"{origin}\n{canonical_url}"

    return hashlib.sha256(claim.encode("utf-8")).hexdigest()


def detect_language(text: str) -> Language:
    han = len(_HAN.findall(text))
    latin = len(_LATIN.findall(text))
    letters = han + latin

    if letters == 0:
        return Language.OTHER

    if han / letters >= _CHINESE_RATIO:
        return Language.ZH

    return Language.EN if latin / letters >= _ENGLISH_RATIO else Language.OTHER


def _without_cdata_marks(markup: str) -> str:
    parts: list[str] = []
    position = 0

    while (start := markup.find(_CDATA_START, position)) >= 0:
        inner = start + len(_CDATA_START)
        end = markup.find(_CDATA_END, inner)

        if end < 0:
            break

        parts.extend((markup[position:start], markup[inner:end]))
        position = end + len(_CDATA_END)

    return "".join((*parts, markup[position:]))


class _TagStripper:
    """Goes through the markup once. What is not closed would otherwise be looked for
    again from every place that opens it, so an end that is missing is remembered."""

    __slots__ = ("_absent", "_markup")

    def __init__(self, markup: str) -> None:
        self._markup = markup
        self._absent: set[str] = set()

    def text(self) -> str:
        parts: list[str] = []
        position = 0

        while (start := self._markup.find("<", position)) >= 0:
            parts.append(self._markup[position:start])
            left, position = self._skipped(start)
            parts.append(left)

            if position == start:
                break

        return "".join((*parts, self._markup[position:]))

    def _skipped(self, start: int) -> tuple[str, int]:
        """What the markup at `start` leaves behind and where it ends, which is `start`
        itself when no tag is closed any more."""

        unseen = self._end_of_unseen(start)

        if unseen is not None:
            return " ", unseen

        if self._markup.startswith("<>", start):
            return "<>", start + 2

        closing = self._end_of_tag(start)

        if closing is None:
            return "", start

        if _BLOCK_BREAK.match(self._markup, start) is not None:
            return "\n", closing + 1

        if _CELL.match(self._markup, start) is not None:
            return " ", closing + 1

        return "", closing + 1

    def _find(self, wanted: str, start: int) -> int | None:
        if wanted in self._absent:
            return None

        found = self._markup.find(wanted, start)

        if found < 0:
            self._absent.add(wanted)

            return None

        return found

    def _end_of_tag(self, start: int) -> int | None:
        """The bracket that closes the tag; one inside of a quoted value does not."""

        position = start

        while (stop := _TAG_STOP.search(self._markup, position)) is not None:
            if stop[0] == ">":
                return stop.start()

            closing = self._find(stop[0][1], stop.end())
            position = stop.end() if closing is None else closing + 1

        return None

    def _end_of_unseen(self, start: int) -> int | None:
        """Where a comment, a script or a style that starts here ends."""

        if self._markup.startswith(_COMMENT_START, start):
            end = self._find(_COMMENT_END, start + len(_COMMENT_START))

            return None if end is None else end + len(_COMMENT_END)

        dropped = _DROPPED_ELEMENT.match(self._markup, start)

        return None if dropped is None else self._after_element(dropped[1], start)

    def _after_element(self, written: str, start: int) -> int | None:
        name = written.lower()

        if name in self._absent:
            return None

        end = _END_TAGS[name].search(self._markup, start)

        if end is None:
            self._absent.add(name)

            return None

        return end.end()


def strip_html(markup: str) -> str:
    """The text of a piece of markup, in time that grows with its length alone."""

    if len(markup) > _MAX_MARKUP:
        # The cut can go through a tag, whose first half would read as text.
        markup = markup[:_MAX_MARKUP].rpartition("<")[0] or markup[:_MAX_MARKUP]

    stripped = _TagStripper(_without_cdata_marks(markup)).text()
    text = _HORIZONTAL_SPACE.sub(" ", html.unescape(stripped))
    lines = (line.strip() for line in text.split("\n"))

    return "\n".join(line for line in lines if line != "")


def parse_datetime(value: str | None, *, fallback: datetime) -> datetime:
    """Accepts ISO 8601 and RFC 2822; naive values are taken as UTC."""

    if value is None or value.strip() == "" or len(value) > _MAX_DATE:
        return fallback

    text = value.strip()
    parsed: datetime | None = None

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except TypeError, ValueError, OverflowError:
            parsed = None

    if parsed is None:
        return fallback

    aware = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)

    try:
        aware.astimezone(UTC)
    except OverflowError:
        # NOTE: A date at the edge of the calendar with an offset has no UTC form
        # (0001-01-01T00:00+08:00, the zero time some feeds print), so it could be
        # parsed and then not stored; it counts as no date at all.
        return fallback

    return aware


def make_title(text: str, *, max_length: int = _TITLE_MAX_LENGTH) -> str:
    first_line = next((line.strip() for line in text.split("\n") if line.strip()), "")

    if len(first_line) <= max_length:
        return first_line

    return first_line[: max_length - 1].rstrip() + "…"


def _capped(text: str, limit: int) -> str:
    kept = _NOT_TEXT.sub("", text[: limit + 1]).strip()

    return kept if len(kept) <= limit else f"{kept[: limit - 1].rstrip()}…"


def _name(text: str | None) -> str | None:
    return (_capped(text, _MAX_NAME) or None) if text is not None else None


def _count(value: int | None) -> int | None:
    return None if value is None else max(-_MAX_COUNT, min(value, _MAX_COUNT))


def _kept_comments(comments: Sequence[Comment]) -> tuple[Comment, ...]:
    return tuple(
        Comment(
            id=_capped(comment.id, _MAX_NAME) or "-",
            author=_name(comment.author),
            text=text,
            score=_count(comment.score),
            url=comment.url if _is_web_link(comment.url or "") else None,
        )
        for comment in comments[:MAX_COMMENTS]
        if (text := _capped(comment.text, _MAX_COMMENT)) != ""
    )


def _kept_engagement(engagement: Engagement | None) -> Engagement | None:
    if engagement is None:
        return None

    return Engagement(
        likes=_count(engagement.likes),
        comments=_count(engagement.comments),
        score=_count(engagement.score),
        shares=_count(engagement.shares),
    )


def build_item(
    *,
    source_id: str,
    kind: ItemKind,
    url: str,
    title: str,
    text: str,
    published_at: datetime,
    canonical_source: str | None = None,
    origin: str | None = None,
    author: str | None = None,
    language_hint: Language | None = None,
    engagement: Engagement | None = None,
    comments: Sequence[Comment] = (),
    tags: Sequence[str] = (),
) -> OnSuccess[SourceItem]:
    """`canonical_source` is the content URL when the discussion page differs from
    the thing it points at; `language_hint` applies when detection is inconclusive.
    `origin` is that of `item_id_for`. Every field is cut to what the service keeps, and
    building an item from the fields of a built one gives the same item."""

    canonical_url = canonicalise_url(canonical_source or url)

    # NOTE: Links go into the email as hrefs; only web links are kept.
    if not (_is_web_link(url) and _is_web_link(canonical_url)):
        return NormaliseError.INVALID_ITEM

    kept_title = _capped(title, _MAX_TITLE)
    kept_text = _capped(text, _MAX_TEXT)
    language = detect_language(f"{kept_title}\n{kept_text}")

    if language == Language.OTHER and language_hint is not None:
        language = language_hint

    try:
        return SourceItem(
            id=item_id_for(canonical_url, origin=origin),
            source_id=source_id,
            kind=kind,
            url=url.strip(),
            canonical_url=canonical_url,
            title=kept_title,
            author=_name(author),
            language=language,
            published_at=published_at,
            text=kept_text,
            engagement=_kept_engagement(engagement),
            comments=_kept_comments(comments),
            tags=tuple(
                kept for tag in tags[:MAX_TAGS] if (kept := _capped(tag, _MAX_TAG))
            ),
        )
    except pydantic.ValidationError:
        return NormaliseError.INVALID_ITEM
