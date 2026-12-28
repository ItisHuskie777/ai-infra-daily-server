from collections.abc import Collection
from collections.abc import Mapping

from app import settings
from app.adapters.http import ImplementsFormPost
from app.context import ImplementsSourceReader
from app.models import SourceKind
from app.sources.bluesky import BlueskyAdapter
from app.sources.hn import HackerNewsAdapter
from app.sources.reddit_api import RedditApiAdapter
from app.sources.rss import RssAdapter
from app.sources.sitemap import SitemapAdapter
from app.sources.x import XAdapter
from app.sources.xiaohongshu import XiaohongshuAdapter
from app.sources.youtube import YoutubeAdapter


def create_adapters(
    forms: ImplementsFormPost, *, known: Collection[str]
) -> Mapping[SourceKind, ImplementsSourceReader]:
    """One for every kind. A setting with a credential is empty in the process of a
    source of another kind."""

    adapters: tuple[ImplementsSourceReader, ...] = (
        RssAdapter(),
        HackerNewsAdapter(),
        BlueskyAdapter(),
        YoutubeAdapter(),
        SitemapAdapter(known=known),
        RedditApiAdapter(
            forms,
            client_id=settings.REDDIT_CLIENT_ID,
            client_secret=settings.REDDIT_CLIENT_SECRET,
        ),
        XiaohongshuAdapter(cookie=settings.XIAOHONGSHU_COOKIE),
        XAdapter(cookie=settings.X_COOKIE),
    )

    return {adapter.kind: adapter for adapter in adapters}
