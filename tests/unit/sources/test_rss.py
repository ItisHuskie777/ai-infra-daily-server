"""Generated feed documents for the RSS adapter (FR1.5, FR2.1).

A feed is a list of entries, each with optional parts, so the input space is the
product of entry shapes. Hypothesis builds RSS 2.0 and Atom documents from entries
whose link and date come from each class the adapter treats differently, and the
oracle is computed from the entries, not from the document. Documents that are not
feeds, and transport failures, are a partition with one example per class.
"""

from datetime import UTC
from datetime import datetime
from xml.sax.saxutils import escape
from xml.sax.saxutils import quoteattr

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.adapters.http import HttpError
from app.models import HackerNewsConfig
from app.models import ItemKind
from app.models import Language
from app.models import SourceCategory
from app.models import SourceItem
from app.repositories._common import from_iso
from app.repositories._common import to_iso
from app.result import is_error
from app.sources import normalise
from app.sources import rss
from app.sources._common import FetchError
from app.sources.rss import RssAdapter
from tests.fakes.http import TableHttp
from tests.fakes.http import response
from tests.fakes.world import START
from tests.unit.sources.conftest import FEED_URL
from tests.unit.sources.conftest import fetch_now
from tests.unit.sources.conftest import light_context
from tests.unit.sources.conftest import make_source

type Entry = tuple[str, str | None, str | None, str]

# Link classes: web links in several spellings, no link, and links that are not web
# links. The second element says whether the adapter keeps the entry.
LINKS: list[tuple[str | None, bool]] = [
    ("https://site.example.com/a", True),
    ("https://Site.example.com/a/?utm_source=feed", True),
    ("http://other.example.net/b?x=1&a=2", True),
    ("https://site.example.com/c#comments", True),
    (None, False),
    ("mailto:author@example.com", False),
    ("/relative/only", False),
]
# Date classes: both accepted formats, a missing date and an unreadable one. The
# second element is the instant expected; None stands for the time of the fetch.
DATES: list[tuple[str | None, datetime | None]] = [
    ("Mon, 02 Nov 2026 08:00:00 GMT", datetime(2026, 11, 2, 8, tzinfo=UTC)),
    ("Mon, 02 Nov 2026 16:00:00 +0800", datetime(2026, 11, 2, 8, tzinfo=UTC)),
    ("2026-11-01T23:30:00Z", datetime(2026, 11, 1, 23, 30, tzinfo=UTC)),
    ("2026-11-01T23:30:00", datetime(2026, 11, 1, 23, 30, tzinfo=UTC)),
    (None, None),
    ("last Tuesday", None),
]
EXPECTED_DATE = dict(DATES)
KEPT = dict(LINKS)

words = st.text(alphabet="abcdefghij", min_size=1, max_size=8)
titles = st.lists(words, min_size=1, max_size=4).map(" ".join)
entries = st.lists(
    st.tuples(
        titles,
        st.sampled_from([link for link, _ in LINKS]),
        st.sampled_from([date for date, _ in DATES]),
        titles,
    ),
    max_size=8,
)


def rss_document(feed: list[Entry]) -> bytes:
    items = "".join(
        "<item>"
        f"<title>{escape(title)}</title>"
        + ("" if link is None else f"<link>{escape(link)}</link>")
        + ("" if date is None else f"<pubDate>{escape(date)}</pubDate>")
        + f"<description>{escape(f'<p>{body}</p>')}</description>"
        "</item>"
        for title, link, date, body in feed
    )

    return (
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
        f"<title>Feed</title>{items}</channel></rss>"
    ).encode()


def atom_document(feed: list[Entry]) -> bytes:
    items = "".join(
        "<entry>"
        f"<title>{escape(title)}</title>"
        + ("" if link is None else f"<link href={quoteattr(link)}/>")
        + ("" if date is None else f"<updated>{escape(date)}</updated>")
        + f'<content type="html">{escape(f"<p>{body}</p>")}</content>'
        "</entry>"
        for title, link, date, body in feed
    )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<feed xmlns="http://www.w3.org/2005/Atom"><title>Feed</title>{items}</feed>'
    ).encode()


def fetch(body: bytes | str, **source: object) -> list[SourceItem] | FetchError:
    http = TableHttp()
    http.serve(FEED_URL, response(FEED_URL, body))
    fetched = fetch_now(RssAdapter(), light_context(http), make_source(**source))  # type: ignore[arg-type]
    assert isinstance(fetched, list | FetchError)

    return fetched


def expected_items(feed: list[Entry]) -> list[tuple[str, str, datetime, str]]:
    return [
        (
            normalise.item_id_for(normalise.canonicalise_url(link), origin="alpha"),
            title,
            EXPECTED_DATE[date] or START,
            body,
        )
        for title, link, date, body in feed
        if link is not None and KEPT[link]
    ]


def summary(items: list[SourceItem]) -> list[tuple[str, str, datetime, str]]:
    return [(item.id, item.title, item.published_at, item.text) for item in items]


@pytest.mark.requirement("FR2.1")
class TestGeneratedFeeds:
    @given(feed=entries)
    def test_every_rss_entry_with_a_web_link_becomes_one_item(
        self, feed: list[Entry]
    ) -> None:
        fetched = fetch(rss_document(feed))

        assert isinstance(fetched, list)
        assert summary(fetched) == expected_items(feed)

    @given(feed=entries)
    def test_every_atom_entry_with_a_web_link_becomes_one_item(
        self, feed: list[Entry]
    ) -> None:
        fetched = fetch(atom_document(feed))

        assert isinstance(fetched, list)
        assert summary(fetched) == expected_items(feed)

    @given(feed=entries)
    def test_rss_and_atom_give_the_same_items(self, feed: list[Entry]) -> None:
        assert fetch(rss_document(feed)) == fetch(atom_document(feed))

    @given(feed=entries)
    def test_every_item_can_be_stored(self, feed: list[Entry]) -> None:
        fetched = fetch(rss_document(feed))
        assert isinstance(fetched, list)

        for item in fetched:
            assert item.source_id == "alpha"
            assert item.url.startswith(("https://", "http://"))
            assert from_iso(to_iso(item.published_at)) == item.published_at


class TestEntryFields:
    DOCUMENT = (
        '<rss version="2.0"><channel><title>Feed</title><item>'
        "<title>Fish &amp; &lt;b&gt;chips&lt;/b&gt;</title>"
        "<link> https://site.example.com/story/?utm_medium=rss </link>"
        "<author>ada@example.com (Ada)</author>"
        "<pubDate>Mon, 02 Nov 2026 08:00:00 GMT</pubDate>"
        "<description>&lt;p&gt;First.&lt;/p&gt;&lt;p&gt;Second.&lt;/p&gt;</description>"
        "<category>ai</category><category> chips </category>"
        "</item></channel></rss>"
    )

    def test_the_fields_of_an_entry_are_cleaned(self) -> None:
        fetched = fetch(self.DOCUMENT)
        assert isinstance(fetched, list)
        (item,) = fetched

        assert item.title == "Fish & chips"
        assert item.url == "https://site.example.com/story/?utm_medium=rss"
        assert item.canonical_url == "https://site.example.com/story"
        assert item.author == "ada@example.com (Ada)"
        assert item.text == "First.\nSecond."
        assert item.tags == ("ai", "chips")
        assert item.published_at == datetime(2026, 11, 2, 8, tzinfo=UTC)
        assert item.language is Language.EN
        assert item.engagement is None

    @pytest.mark.parametrize(
        ("category", "kind"),
        [
            (SourceCategory.VENDOR, ItemKind.PRIMARY),
            (SourceCategory.PAPER, ItemKind.PRIMARY),
            (SourceCategory.MEDIA, ItemKind.MEDIA),
            (SourceCategory.AUTHOR, ItemKind.COMMENTARY),
            (SourceCategory.COMMUNITY, ItemKind.DISCUSSION),
        ],
    )
    def test_the_kind_of_an_item_follows_the_category_of_its_source(
        self, category: SourceCategory, kind: ItemKind
    ) -> None:
        fetched = fetch(self.DOCUMENT, category=category)
        assert isinstance(fetched, list)

        assert [item.kind for item in fetched] == [kind]

    def test_the_language_of_the_source_is_used_when_the_text_has_no_letters(
        self,
    ) -> None:
        document = (
            '<rss version="2.0"><channel><item><title>2026</title>'
            "<link>https://site.example.com/n</link></item></channel></rss>"
        )

        fetched = fetch(document, language=Language.ZH)
        assert isinstance(fetched, list)

        assert [item.language for item in fetched] == [Language.ZH]

    def test_an_entry_without_a_title_is_skipped(self) -> None:
        document = (
            '<rss version="2.0"><channel>'
            "<item><link>https://site.example.com/untitled</link></item>"
            "<item><title>Kept</title><link>https://site.example.com/k</link></item>"
            "</channel></rss>"
        )

        fetched = fetch(document)
        assert isinstance(fetched, list)

        assert [item.title for item in fetched] == ["Kept"]

    def test_atom_content_is_preferred_to_the_summary(self) -> None:
        document = (
            '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T</title>'
            '<link href="https://site.example.com/t"/><summary>Short</summary>'
            '<content type="html">&lt;b&gt;Full&lt;/b&gt; text</content>'
            '<author><name>Ada</name></author><category term="ai"/>'
            "<published>2026-11-01T10:00:00Z</published>"
            "<updated>2026-11-02T10:00:00Z</updated></entry></feed>"
        )

        fetched = fetch(document)
        assert isinstance(fetched, list)
        (item,) = fetched

        assert item.text == "Full text"
        assert item.author == "Ada"
        assert item.tags == ("ai",)
        assert item.published_at == datetime(2026, 11, 1, 10, tzinfo=UTC)


class TestParseFeed:
    @pytest.mark.parametrize(
        "body",
        [
            b" ",
            b"plain text",
            b"<html><body><p>A web page</p></body></html>",
            b'{"items": []}',
            b"<?xml version='1.0'?>",
            b"\xff\xfe\x00\x01",
        ],
    )
    def test_a_document_that_is_not_a_feed_is_a_parse_failure(
        self, body: bytes
    ) -> None:
        assert rss.parse_feed(body) is FetchError.PARSE_FAILED

    def test_an_empty_body_is_a_parse_failure(self) -> None:
        assert rss.parse_feed(b"") is FetchError.PARSE_FAILED

    @pytest.mark.parametrize(
        "body",
        [
            b'<rss version="2.0"><channel><title>Empty</title></channel></rss>',
            b'<feed xmlns="http://www.w3.org/2005/Atom"><title>Empty</title></feed>',
        ],
    )
    def test_a_feed_without_entries_is_an_empty_list(self, body: bytes) -> None:
        assert rss.parse_feed(body) == []

    def test_a_feed_cut_off_in_the_middle_keeps_the_entries_read_so_far(self) -> None:
        entries = rss.parse_feed(b"<rss><channel><item><title>First</title>")

        assert not is_error(entries)
        assert [entry.title for entry in entries] == ["First"]

    def test_text_field_reads_only_non_blank_strings(self) -> None:
        raw = {"a": " x ", "b": "  ", "c": 3, "d": None}

        assert rss.text_field(raw, "a") == "x"
        assert rss.text_field(raw, "b") is None
        assert rss.text_field(raw, "c") is None
        assert rss.text_field(raw, "d") is None
        assert rss.text_field(raw, "missing") is None


@pytest.mark.requirement("FR1.5")
class TestFailures:
    @pytest.mark.parametrize("status", [301, 404, 429, 500, 503])
    def test_a_status_outside_200_to_299_is_a_fetch_failure(self, status: int) -> None:
        http = TableHttp()

        http.serve(
            FEED_URL, response(FEED_URL, TestEntryFields.DOCUMENT, status=status)
        )

        fetched = fetch_now(RssAdapter(), light_context(http), make_source())

        assert fetched is FetchError.FETCH_FAILED

    @pytest.mark.parametrize("error", list(HttpError))
    def test_a_transport_error_is_a_fetch_failure(self, error: HttpError) -> None:
        http = TableHttp()
        http.serve(FEED_URL, error)

        fetched = fetch_now(RssAdapter(), light_context(http), make_source())

        assert fetched is FetchError.FETCH_FAILED

    def test_a_page_that_is_not_a_feed_is_a_parse_failure(self) -> None:
        assert fetch("<html><body>Moved</body></html>") is FetchError.PARSE_FAILED

    def test_a_source_of_another_kind_is_unsupported(self) -> None:
        source = make_source(
            HackerNewsConfig(mode="front", min_points=0, comment_limit=0)
        )

        http = TableHttp()

        fetched = fetch_now(RssAdapter(), light_context(http), source)

        assert fetched is FetchError.UNSUPPORTED
        assert http.gets == []

    def test_the_adapter_asks_for_the_address_of_the_source_once(self) -> None:
        http = TableHttp()
        http.serve(FEED_URL, response(FEED_URL, TestEntryFields.DOCUMENT))

        fetch_now(RssAdapter(), light_context(http), make_source())

        assert http.gets == [FEED_URL]
        assert RssAdapter().kind == "rss"

    @pytest.mark.requirement("QA2")
    def test_an_entry_dated_with_the_zero_time_of_go_can_be_stored(self) -> None:
        fetched = fetch(
            rss_document(
                [
                    (
                        "old",
                        "https://site.example.com/old",
                        "0001-01-01T00:00:00+08:00",
                        "x",
                    )
                ]
            )
        )

        assert isinstance(fetched, list)
        (item,) = fetched

        assert from_iso(to_iso(item.published_at)) == item.published_at

    @pytest.mark.requirement("QA2")
    def test_one_entry_with_a_malformed_link_does_not_lose_the_others(self) -> None:
        fetched = fetch(
            rss_document(
                [
                    ("good", "https://site.example.com/good", None, "x"),
                    ("bad", "https://[broken/x", None, "x"),
                ]
            )
        )

        assert isinstance(fetched, list)
        assert [item.title for item in fetched] == ["good"]
