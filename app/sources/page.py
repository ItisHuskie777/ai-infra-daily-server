import re
from html.parser import HTMLParser
from typing import override
from urllib.parse import urljoin
from urllib.parse import urlsplit

from app import settings
from app.models import Model
from app.sources import normalise

_TEXT_TAGS = frozenset({"li", "blockquote", "h1", "h2", "h3"})
# Where a page marks its article, only that part is read.
_ARTICLE_TAGS = frozenset({"article", "main"})
_MIN_ARTICLE_CHARACTERS = 200
# Page furniture: menus, banners and scripts hold links that are not the article's.
_CHROME_TAGS = frozenset(
    {"nav", "header", "footer", "aside", "form", "script", "style", "noscript"}
)
_META_KEYS = frozenset(
    {
        "og:title",
        "og:description",
        "description",
        "article:published_time",
    }
)
# An address written out in Chinese text ends at the first character outside ASCII.
_PLAIN_URL = re.compile(r"https?://[^\s<>\"')\]\u0080-\U0010ffff]+")
_SPACE = re.compile(r"\s+")
# The pages of large sites are about a million characters, nearly all of them scripts.
_MAX_MARKUP = 3_000_000
_MAX_LINKS = 1_000
# Far more than anything after this reads of the text, the title or the words of a link.
_MAX_TEXT = 50_000
_MAX_LINE = 500
_NOT_A_PAGE = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".mp4",
    ".zip",
    ".exe",
    ".dmg",
    ".apk",
    ".js",
    ".css",
)


class PageLink(Model):
    url: str
    # The words the article links with; empty for an address written out in the text.
    text: str


class Page(Model):
    """What an article page says about itself and what its body links to."""

    # Where it was in the end, after every redirect.
    url: str
    title: str
    description: str
    text: str
    published: str | None
    links: tuple[PageLink, ...]


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.links: list[tuple[str, str]] = []
        self.article_text_parts: list[str] = []
        self.article_links: list[tuple[str, str]] = []
        self._in_title = False
        self._in_paragraph = False
        self._text_depth = 0
        self._chrome_depth = 0
        self._article_depth = 0
        self._href: str | None = None
        self._link_parts: list[str] = []

    @property
    def _in_body_text(self) -> bool:
        return self._chrome_depth == 0 and (self._in_paragraph or self._text_depth > 0)

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}

        if tag == "meta":
            key = values.get("property") or values.get("name") or ""

            if key.lower() in _META_KEYS and values.get("content", "").strip() != "":
                self.meta.setdefault(key.lower(), values["content"].strip())
        elif tag == "title":
            self._in_title = True
        elif tag in _CHROME_TAGS:
            self._chrome_depth += 1
        elif tag in _ARTICLE_TAGS:
            self._article_depth += 1
        elif tag == "p":
            # NOTE: Paragraphs do not nest; an unclosed one ends where the next starts.
            self._in_paragraph = True
            self._add_text("\n")
        elif tag in _TEXT_TAGS:
            self._text_depth += 1
            self._add_text("\n")
        elif tag == "a" and self._in_body_text and values.get("href", "") != "":
            self._href = values["href"]
            self._link_parts = []

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif tag in _CHROME_TAGS:
            self._chrome_depth = max(0, self._chrome_depth - 1)
        elif tag in _ARTICLE_TAGS:
            self._article_depth = max(0, self._article_depth - 1)
        elif tag == "p":
            self._in_paragraph = False
        elif tag in _TEXT_TAGS:
            self._text_depth = max(0, self._text_depth - 1)
        elif tag == "a" and self._href is not None:
            link = (self._href, "".join(self._link_parts))
            self.links.append(link)

            if self._article_depth > 0:
                self.article_links.append(link)

            self._href = None

    def _add_text(self, text: str) -> None:
        self.text_parts.append(text)

        if self._article_depth > 0:
            self.article_text_parts.append(text)

    @override
    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)

        if not self._in_body_text:
            return

        self._add_text(data)

        if self._href is not None:
            self._link_parts.append(data)


def json_size(model: Model) -> int:
    """In bytes, as it goes from the process that reads to the one that asked."""

    return len(model.model_dump_json().encode())


def _flat(text: str) -> str:
    return _SPACE.sub(" ", text).strip()


def _lines(parts: list[str]) -> str:
    lines = [_flat(line) for line in "".join(parts).split("\n")]

    return "\n".join(line for line in lines if line != "")


def site_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()

    return host.removeprefix("www.")


def same_site(first: str, second: str) -> bool:
    """True for one host and for a host and its sub-domain; `infoq.cn` and `infoq.com`
    are different sites."""

    a, b = site_of(first), site_of(second)

    return a == b or a.endswith(f".{b}") or b.endswith(f".{a}")


def _is_article_address(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        # NOTE: urlsplit raises on a malformed bracketed host; such a link is no
        # article.
        return False

    if parts.scheme.lower() not in {"http", "https"} or parts.hostname is None:
        return False

    # NOTE: A bare home page names an organisation, not something it published.
    if parts.path in {"", "/"} and parts.query == "":
        return False

    return not parts.path.lower().endswith(_NOT_A_PAGE)


def _outbound_links(
    found: list[tuple[str, str]], text: str, *, base_url: str, room: int
) -> tuple[PageLink, ...]:
    """The first ones that go into so many bytes of JSON."""

    written_out = [(match.rstrip(".,;:"), "") for match in _PLAIN_URL.findall(text)]
    links: dict[str, PageLink] = {}

    for href, label in [*found, *written_out][:_MAX_LINKS]:
        try:
            url = urljoin(base_url, href.strip())
        except ValueError:
            # NOTE: urljoin splits the link and raises on a malformed host.
            continue

        if not _is_article_address(url) or same_site(url, base_url):
            continue

        key = normalise.canonicalise_url(url)

        if key in links:
            continue

        link = PageLink(url=normalise.tidy_url(url), text=_flat(label)[:_MAX_LINE])

        # NOTE: No item can have such an address, so there is no use in following it.
        if len(link.url) > normalise.MAX_URL:
            continue

        # With the comma behind it.
        room -= json_size(link) + 1

        if room < 0:
            break

        links[key] = link

    return tuple(links.values())


def read_page(markup: str, *, base_url: str) -> Page:
    """Pure: the title, the body text and the links of an article page. Only links
    inside paragraphs, list items and quotes count, to other sites than `base_url`,
    and only those of the `<article>` or `<main>` part when the page has one; menus,
    footers and advertisements are left out."""

    parser = _PageParser()
    parser.feed(markup[:_MAX_MARKUP])
    parser.close()
    text = _lines(parser.article_text_parts)
    links = parser.article_links

    if len(text) < _MIN_ARTICLE_CHARACTERS:
        text = _lines(parser.text_parts)
        links = parser.links

    without_links = Page(
        url=base_url,
        title=_flat(parser.meta.get("og:title") or "".join(parser.title_parts))[
            :_MAX_LINE
        ],
        description=_flat(
            parser.meta.get("og:description") or parser.meta.get("description") or ""
        )[:_MAX_TEXT],
        text=text[:_MAX_TEXT],
        published=parser.meta.get("article:published_time", "")[:_MAX_LINE] or None,
        links=(),
    )

    room = settings.ORIGINAL_PAGE_BYTES - json_size(without_links)

    return without_links.model_copy(
        update={"links": _outbound_links(links, text, base_url=base_url, room=room)}
    )
