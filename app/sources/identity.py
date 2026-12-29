from urllib.parse import urlsplit

from app.models import HackerNewsConfig
from app.models import ItemKind
from app.models import RedditConfig
from app.models import RssConfig
from app.models import SitemapConfig
from app.models import Source
from app.models import SourceCategory
from app.sources import page

_KIND_OF_CATEGORY: dict[SourceCategory, ItemKind] = {
    SourceCategory.VENDOR: ItemKind.PRIMARY,
    SourceCategory.PAPER: ItemKind.PRIMARY,
    SourceCategory.MEDIA: ItemKind.MEDIA,
    SourceCategory.AUTHOR: ItemKind.COMMENTARY,
    SourceCategory.COMMUNITY: ItemKind.DISCUSSION,
}


def kind_of(source: Source) -> ItemKind:
    """What the items of the source are to a story."""

    match source.config:
        case HackerNewsConfig() | RedditConfig():
            return ItemKind.DISCUSSION
        case RssConfig() | SitemapConfig():
            return _KIND_OF_CATEGORY[source.category]
        case _:
            return ItemKind.COMMENTARY


def origin_of(source: Source) -> str:
    """Who vouches for what an item says, for `normalise.item_id_for`. Each source is an
    origin of its own but for two groups: the lists of Hacker News show the same
    stories, and the feeds of one archive the same papers."""

    match source.config:
        case HackerNewsConfig():
            return "hn"
        case RssConfig(url=url) if source.category is SourceCategory.PAPER:
            return f"papers:{urlsplit(url).hostname}"
        case _:
            return source.id


def is_at_own_site(source: Source, url: str) -> bool:
    """Whether the address belongs to the site that publishes the source. Of several
    reports with one address, that source has the word of the publisher."""

    match source.config:
        case RssConfig(url=own) | SitemapConfig(url=own):
            return page.same_site(url, own)
        case _:
            return False


def home_of(source: Source) -> str | None:
    """The front page of the site that publishes the source. The address of a feed is
    not for readers: it can contain a key."""

    match source.config:
        case RssConfig(url=own) | SitemapConfig(url=own):
            return f"https://{urlsplit(own).hostname}/"
        case _:
            return None
