"""Who an item comes from. The id of an item is made of that and its address, so nobody
can take the place of a publisher by naming the publisher's address first."""

import pytest

from app.models import BlueskyConfig
from app.models import HackerNewsConfig
from app.models import ItemKind
from app.models import RedditConfig
from app.models import RssConfig
from app.models import SitemapConfig
from app.models import SourceCategory
from app.models import SourceConfig
from app.sources import identity
from app.sources import normalise
from tests.unit.sources.conftest import make_source

_FRONT = HackerNewsConfig(mode="front", min_points=0, comment_limit=0)
_SEARCH = HackerNewsConfig(mode="search", query="x", min_points=0, comment_limit=0)
_ADDRESS = "https://vendor.example.org/a"


@pytest.mark.requirement("FR2.1")
class TestOrigin:
    def test_two_sources_with_one_address_give_two_ids(self) -> None:
        ids = {
            normalise.item_id_for(_ADDRESS, origin=origin)
            for origin in ("vendor", "hn", None)
        }

        assert len(ids) == 3

    def test_the_lists_of_hacker_news_are_one_origin(self) -> None:
        front = make_source(_FRONT).model_copy(update={"id": "hn-front"})
        search = make_source(_SEARCH).model_copy(update={"id": "hn-search"})

        assert identity.origin_of(front) == identity.origin_of(search)

    def test_a_paper_in_two_feeds_of_one_archive_is_one_item(self) -> None:
        def feed(id_: str, host: str, category: SourceCategory) -> str:
            config = RssConfig(url=f"https://{host}/{id_}")
            source = make_source(config, category=category)

            return identity.origin_of(source.model_copy(update={"id": id_}))

        paper, media = SourceCategory.PAPER, SourceCategory.MEDIA
        first = feed("cs.AI", "rss.arxiv.org", paper)

        assert first == feed("cs.LG", "rss.arxiv.org", paper)
        assert first != feed("cs.AI", "papers.example.org", paper)
        assert first != feed("cs.AI", "rss.arxiv.org", media)
        # Many authors share the host of a platform, so a host alone vouches for nobody.
        assert feed("a", "medium.com", media) != feed("b", "medium.com", media)


class TestKind:
    @pytest.mark.parametrize(
        ("config", "category", "kind"),
        [
            (_FRONT, SourceCategory.VENDOR, ItemKind.DISCUSSION),
            (
                RedditConfig(subreddit="a", sort="top", limit=1),
                SourceCategory.VENDOR,
                ItemKind.DISCUSSION,
            ),
            (
                BlueskyConfig(mode="author", handle="a"),
                SourceCategory.VENDOR,
                ItemKind.COMMENTARY,
            ),
            (
                SitemapConfig(url=_ADDRESS, prefix=_ADDRESS),
                SourceCategory.VENDOR,
                ItemKind.PRIMARY,
            ),
            (RssConfig(url=_ADDRESS), SourceCategory.MEDIA, ItemKind.MEDIA),
        ],
    )
    def test_a_platform_gives_the_kind_and_a_feed_its_category(
        self, config: SourceConfig, category: SourceCategory, kind: ItemKind
    ) -> None:
        assert identity.kind_of(make_source(config, category=category)) is kind


class TestOwnSite:
    @pytest.mark.parametrize(
        ("config", "is_own"),
        [
            (RssConfig(url="https://www.vendor.example.org/feed"), True),
            (RssConfig(url="https://rss.vendor.example.org/feed"), True),
            (RssConfig(url="https://mirror.example.net/vendor.xml"), False),
            (SitemapConfig(url="https://vendor.example.org/s", prefix="h"), True),
            (_FRONT, False),
        ],
    )
    def test_the_site_of_the_feed_has_the_word(
        self, config: SourceConfig, is_own: bool
    ) -> None:
        assert identity.is_at_own_site(make_source(config), _ADDRESS) is is_own
