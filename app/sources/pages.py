import asyncio
from collections.abc import Collection
from collections.abc import Sequence

from app import logging
from app import settings
from app.adapters.http import ImplementsHttp
from app.models import RssConfig
from app.models import Source
from app.models import SourceCategory
from app.models import SourceItem
from app.result import is_error
from app.sources import identity
from app.sources import normalise
from app.sources import page
from app.sources.page import Page

logger = logging.get_logger(__name__)


async def _read_article(
    http: ImplementsHttp, url: str, *, timeout_seconds: float
) -> Page | None:
    response = await http.get(url, timeout_seconds=timeout_seconds)

    if is_error(response) or not response.ok:
        return None

    if "html" not in response.headers.get("content-type", "html"):
        return None

    # NOTE: Often at another site: DeepMind sends the readers of its largest
    # announcements to the blog of Google.
    return page.read_page(response.text, base_url=response.url)


async def read_articles(http: ImplementsHttp, urls: Sequence[str]) -> dict[str, Page]:
    """By address. One after another, up to a number and a time for one run; a page that
    could not be read is left out."""

    articles: dict[str, Page] = {}

    try:
        async with asyncio.timeout(settings.SOURCE_PAGES_SECONDS):
            for url in urls[: settings.SOURCE_PAGES_PER_RUN]:
                article = await _read_article(
                    http, url, timeout_seconds=settings.SOURCE_PAGE_TIMEOUT_SECONDS
                )

                if article is not None:
                    articles[url] = article
    except TimeoutError:
        logger.warning(
            "Reading the pages of a source took too long.",
            extra={"read": len(articles)},
        )

    return articles


async def read_linked(http: ImplementsHttp, urls: Sequence[str]) -> dict[str, Page]:
    """By address. All at once, since they are pages of different sites."""

    read = await asyncio.gather(
        *(
            _read_article(
                http, url, timeout_seconds=settings.ORIGINAL_FETCH_TIMEOUT_SECONDS
            )
            for url in urls
        )
    )

    return {
        url: article
        for url, article in zip(urls, read, strict=True)
        if article is not None
    }


def _lacks_text(source: Source, item: SourceItem, known: Collection[str]) -> bool:
    return (
        len(item.text) < settings.THIN_CONTENT_CHARACTERS
        and item.canonical_url not in known
        and identity.is_at_own_site(source, item.canonical_url)
    )


async def with_page_text(
    http: ImplementsHttp,
    source: Source,
    items: Sequence[SourceItem],
    *,
    known: Collection[str],
) -> list[SourceItem]:
    """Several vendors publish a feed of headlines, and what they announce would be
    judged and summarised from a headline alone. For those, the page of a new article is
    read once; an article keeps the text of the feed when its page gives no more."""

    if source.category is not SourceCategory.VENDOR or not isinstance(
        source.config, RssConfig
    ):
        return list(items)

    wanted = [item for item in items if _lacks_text(source, item, known)]
    articles = await read_articles(http, [item.url for item in wanted])

    logger.info(
        "Read pages for the text a feed lacks.",
        extra={"source": source.id, "wanted": len(wanted), "read": len(articles)},
    )

    return [
        item
        if (article := articles.get(item.url)) is None
        or len(article.text) <= len(item.text)
        else item.model_copy(update={"text": article.text[: normalise.MAX_TEXT]})
        for item in items
    ]
