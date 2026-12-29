import html
import re
from collections.abc import Collection
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import override

from app import logging
from app.context import FetchContext
from app.context import ImplementsSourceReader
from app.models import SitemapConfig
from app.models import Source
from app.models import SourceItem
from app.models import SourceKind
from app.result import OnSuccess
from app.result import is_error
from app.sources import identity
from app.sources import normalise
from app.sources import pages
from app.sources._common import FetchError
from app.sources._common import answered
from app.sources.page import Page

logger = logging.get_logger(__name__)

# A page that changed longer ago holds no news, whatever its date turns out to be.
_NEWS_DAYS = 7
_NO_DATE = datetime(1, 1, 2, tzinfo=UTC)
# The two fields of an entry that count; the format has no nesting and no attributes.
_ENTRY = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>\s*<lastmod>\s*([^<\s]+)\s*</lastmod>")


def _changed_pages(markup: str, prefix: str, *, now: datetime) -> list[str]:
    """The pages under `prefix` that changed of late, the latest first. A page without a
    date is an overview, which changes with every article."""

    dated = [
        (normalise.parse_datetime(changed, fallback=_NO_DATE), html.unescape(address))
        for address, changed in _ENTRY.findall(markup)
        if address.startswith(prefix)
    ]

    cutoff = now - timedelta(days=_NEWS_DAYS)

    return [address for at, address in sorted(dated, reverse=True) if at >= cutoff]


def _to_item(source: Source, address: str, article: Page) -> OnSuccess[SourceItem]:
    published = normalise.parse_datetime(article.published, fallback=_NO_DATE)

    if published == _NO_DATE:
        return FetchError.PARSE_FAILED

    return normalise.build_item(
        source_id=source.id,
        origin=identity.origin_of(source),
        kind=identity.kind_of(source),
        url=address,
        title=article.title,
        text=article.text or article.description,
        published_at=published,
        language_hint=source.language,
    )


class SitemapAdapter(ImplementsSourceReader):
    """Each new page is asked for once, one after another. `known` are the canonical
    addresses of those the service has."""

    __slots__ = ("_known",)

    def __init__(self, *, known: Collection[str]) -> None:
        self._known = known

    @property
    @override
    def kind(self) -> SourceKind:
        return "sitemap"

    @override
    async def fetch(
        self, ctx: FetchContext, source: Source
    ) -> OnSuccess[list[SourceItem]]:
        config = source.config

        if not isinstance(config, SitemapConfig):
            return FetchError.UNSUPPORTED

        response = await ctx.http.get(config.url)

        if not answered(response):
            return FetchError.FETCH_FAILED

        if "<urlset" not in response.text:
            return FetchError.PARSE_FAILED

        new = [
            address
            for address in _changed_pages(
                response.text, config.prefix, now=ctx.clock.now()
            )
            if normalise.canonicalise_url(address) not in self._known
        ]

        items: list[SourceItem] = []

        for address, article in (await pages.read_articles(ctx.http, new)).items():
            item = _to_item(source, address, article)

            if is_error(item):
                logger.debug(
                    "Skipped a page that is no article.",
                    extra={"source": source.id, "url": address},
                )

                continue

            items.append(item)

        return items
