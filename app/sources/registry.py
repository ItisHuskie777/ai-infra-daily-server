from app import settings
from app.context import ImplementsSourceAdapter
from app.sources.bluesky import BlueskyAdapter
from app.sources.hn import HackerNewsAdapter
from app.sources.rss import RssAdapter
from app.sources.x import XAdapter
from app.sources.xiaohongshu import XiaohongshuAdapter
from app.sources.youtube import YoutubeAdapter

# Reddit is missing: its adapter needs credentials (`app/content/source_policy.py`).
ADAPTERS: dict[str, ImplementsSourceAdapter] = {
    adapter.kind: adapter
    for adapter in (
        RssAdapter(),
        HackerNewsAdapter(),
        BlueskyAdapter(),
        YoutubeAdapter(),
        XiaohongshuAdapter(cookie=settings.XIAOHONGSHU_COOKIE),
        XAdapter(cookie=settings.X_COOKIE),
    )
}
