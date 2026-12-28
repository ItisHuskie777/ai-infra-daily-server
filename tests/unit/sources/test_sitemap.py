"""A publisher without a feed keeps a list of its pages for search engines. New pages
are found there, and each says itself what it is called and when it was published."""

from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from app import settings
from app.models import ItemKind
from app.models import SitemapConfig
from app.models import SourceCategory
from app.models import SourceItem
from app.sources._common import FetchError
from app.sources.sitemap import SitemapAdapter
from tests.fakes.http import TableHttp
from tests.fakes.http import response
from tests.fakes.world import START
from tests.unit.sources.conftest import fetch_now
from tests.unit.sources.conftest import light_context
from tests.unit.sources.conftest import make_source

_LIST = "https://vendor.example.org/sitemap.xml"
_NEWS = "https://vendor.example.org/news/"
_SOURCE = make_source(
    SitemapConfig(url=_LIST, prefix=_NEWS), category=SourceCategory.VENDOR
)
_BODY = "What was announced, at length. " * 12


def _entry(address: str, changed: datetime | None) -> str:
    date = "" if changed is None else f"<lastmod>{changed.isoformat()}</lastmod>"

    return f"<url>\n<loc>{address}</loc>\n{date}\n</url>"


def _site(*entries: str) -> TableHttp:
    http = TableHttp()
    http.serve(_LIST, f"<?xml version='1.0'?><urlset>{''.join(entries)}</urlset>")

    return http


def _publish(http: TableHttp, address: str, *, date: str = "2026-11-01") -> None:
    published = f'<meta property="article:published_time" content="{date}">'

    http.serve(
        address,
        response(
            address,
            f'<meta property="og:title" content="A title">{published if date else ""}'
            f"<article><p>{_BODY}</p></article>",
            headers={"content-type": "text/html"},
        ),
    )


def _fetch(http: TableHttp, *, known: frozenset[str] = frozenset()) -> list[SourceItem]:
    fetched = fetch_now(SitemapAdapter(known=known), light_context(http), _SOURCE)
    assert isinstance(fetched, list)

    return fetched


class TestArticles:
    def test_a_new_page_becomes_an_item_with_its_own_title_text_and_date(self) -> None:
        http = _site(_entry(f"{_NEWS}model", START - timedelta(hours=1)))
        _publish(http, f"{_NEWS}model")

        (item,) = _fetch(http)

        assert item.title == "A title"
        assert item.text == _BODY.strip()
        assert item.published_at == datetime(2026, 11, 1, tzinfo=UTC)
        assert item.kind is ItemKind.PRIMARY
        assert item.canonical_url == f"{_NEWS}model"

    def test_only_new_pages_of_the_section_are_asked_for_the_latest_first(self) -> None:
        def changed(hours: int, address: str) -> str:
            return _entry(address, START - timedelta(hours=hours))

        http = _site(
            changed(3, f"{_NEWS}second"),
            changed(2, f"{_NEWS}first"),
            changed(2, f"{_NEWS}known"),
            changed(2, "https://vendor.example.org/careers/a"),
            changed(24 * 30, f"{_NEWS}old"),
            _entry(f"{_NEWS}overview", None),
        )

        _fetch(http, known=frozenset({f"{_NEWS}known"}))

        assert http.gets == [_LIST, f"{_NEWS}first", f"{_NEWS}second"]

    def test_the_pages_of_one_run_are_limited(self) -> None:
        http = _site(*(_entry(f"{_NEWS}{n}", START) for n in range(50)))

        _fetch(http)

        assert len(http.gets) == 1 + settings.SOURCE_PAGES_PER_RUN

    def test_a_page_without_a_date_is_no_article(self) -> None:
        http = _site(_entry(f"{_NEWS}topics", START))
        _publish(http, f"{_NEWS}topics", date="")

        assert _fetch(http) == []


@pytest.mark.requirement("FR1.5")
class TestFailures:
    @pytest.mark.parametrize(
        ("body", "status", "expected"),
        [
            ("<urlset></urlset>", 503, FetchError.FETCH_FAILED),
            ("<html>Moved</html>", 200, FetchError.PARSE_FAILED),
        ],
    )
    def test_no_list_is_an_error(
        self, body: str, status: int, expected: FetchError
    ) -> None:
        http = TableHttp()
        http.serve(_LIST, response(_LIST, body, status=status))
        adapter = SitemapAdapter(known=())

        assert fetch_now(adapter, light_context(http), _SOURCE) is expected
        assert adapter.kind == "sitemap"

    def test_a_source_of_another_kind_is_unsupported(self) -> None:
        fetched = fetch_now(
            SitemapAdapter(known=()), light_context(TableHttp()), make_source()
        )

        assert fetched is FetchError.UNSUPPORTED
