"""Several vendors publish headlines only. The page of a new article is read once, for
its text, and nothing else is asked of the site."""

import asyncio

import pytest

from app import settings
from app.adapters.http import HttpError
from app.adapters.http import HttpResponse
from app.models import ItemKind
from app.models import RssConfig
from app.models import SourceCategory
from app.models import SourceItem
from app.sources import normalise
from app.sources import pages
from tests.fakes.http import TableHttp
from tests.fakes.http import response
from tests.fakes.world import START
from tests.instrumentation import logs
from tests.unit.sources.conftest import make_source

_SITE = "https://vendor.example.org"
_VENDOR = make_source(RssConfig(url=f"{_SITE}/feed"), category=SourceCategory.VENDOR)
_ARTICLE = "What the model does and what it costs. " * 12


def _item(slug: str, *, text: str = "", site: str = _SITE) -> SourceItem:
    item = normalise.build_item(
        source_id="alpha",
        kind=ItemKind.PRIMARY,
        url=f"{site}/{slug}?utm_source=rss",
        title=f"Title of {slug}",
        text=text,
        published_at=START,
    )

    assert isinstance(item, SourceItem)

    return item


def _page(url: str, **changes: object) -> HttpResponse:
    return response(
        url,
        f"<html><article><p>{_ARTICLE}</p></article></html>",
        headers={"content-type": "text/html; charset=utf-8"},
    ).model_copy(update=changes)


def _serving(*items: SourceItem) -> TableHttp:
    http = TableHttp()

    for item in items:
        http.serve(item.url, _page(item.url))

    return http


class TestText:
    async def test_a_headline_gets_the_text_of_its_page(self) -> None:
        item = _item("a", text="A line.")

        (read,) = await pages.with_page_text(
            _serving(item), _VENDOR, [item], known=set()
        )

        assert read.text == _ARTICLE.strip()
        assert read.model_copy(update={"text": item.text}) == item

    @pytest.mark.parametrize(
        "reply",
        [
            HttpError.TIMEOUT,
            _page(_SITE, status=403),
            _page(_SITE, headers={"content-type": "application/pdf"}),
            _page(_SITE, body=b"<p>Hi</p>"),
        ],
    )
    async def test_without_a_page_the_text_of_the_feed_stays(
        self, reply: HttpResponse | HttpError
    ) -> None:
        item = _item("a", text="A line.")
        http = TableHttp()
        http.serve(item.url, reply)

        assert await pages.with_page_text(http, _VENDOR, [item], known=set()) == [item]

    async def test_no_more_of_a_page_is_kept_than_of_a_feed(self) -> None:
        item = _item("a")
        http = TableHttp()
        http.serve(item.url, _page(item.url, body=b"<p>" + b"x" * 40_000))

        (read,) = await pages.with_page_text(http, _VENDOR, [item], known=set())

        assert read.text == "x" * normalise.MAX_TEXT


class TestPoliteness:
    async def test_only_new_articles_of_the_own_site_without_a_text_are_asked_for(
        self,
    ) -> None:
        new = _item("new")
        known = _item("known")
        full = _item("full", text="x" * settings.THIN_CONTENT_CHARACTERS)
        elsewhere = _item("a", site="https://other.example.net")
        items = [new, known, full, elsewhere]
        http = _serving(*items)

        await pages.with_page_text(http, _VENDOR, items, known={known.canonical_url})

        assert http.gets == [new.url]

    async def test_a_source_that_is_no_vendor_is_left_as_it_is(self) -> None:
        item = _item("a")
        http = _serving(item)
        media = _VENDOR.model_copy(update={"category": SourceCategory.MEDIA})

        assert await pages.with_page_text(http, media, [item], known=set()) == [item]
        assert http.gets == []

    async def test_the_pages_of_one_run_are_limited(self) -> None:
        items = [_item(f"n{n}") for n in range(settings.SOURCE_PAGES_PER_RUN + 3)]
        http = _serving(*items)

        read = await pages.with_page_text(http, _VENDOR, items, known=set())

        assert http.gets == [i.url for i in items[: settings.SOURCE_PAGES_PER_RUN]]
        assert [item.id for item in read] == [item.id for item in items]

    async def test_what_was_read_in_time_is_kept(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The deadline of a source would otherwise cost all of its news."""

        class Slow(TableHttp):
            async def get(self, url: str, **options: object) -> object:
                if len(self.gets) > 0:
                    await asyncio.Event().wait()

                return await super().get(url, **options)

        monkeypatch.setattr(settings, "SOURCE_PAGES_SECONDS", 0.05)
        items = [_item("a"), _item("b")]
        http = Slow()
        http.serve(items[0].url, _page(items[0].url))

        read = await pages.with_page_text(http, _VENDOR, items, known=set())

        assert [len(item.text) > 0 for item in read] == [True, False]

        assert logs.interface_record(
            caplog, "Reading the pages of a source took too long."
        ) == {"read": 1}


async def test_a_page_knows_where_it_was_in_the_end() -> None:
    """A shortened link leads to the original and is no address of it."""

    short, final = "https://t.example.net/x", "https://lab.example.org/model"
    http = TableHttp()
    http.serve(short, _page(final))

    read = await pages.read_linked(http, [short])

    assert read[short].url == final
