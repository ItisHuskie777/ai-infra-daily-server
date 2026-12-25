"""Partition and boundary tests for the adapters that read JSON, Atom and rendered
pages: Hacker News, Reddit, Bluesky, YouTube, X and Xiaohongshu.

Each adapter maps a vendor document to items and maps every way the vendor can fail
to an error value (FR1.5). The tests give each class of reply once: a good document,
entries the adapter must skip, a document of the wrong shape, a bad status and a
transport error. The HTTP client and the browser are fakes, so the two browser-read
adapters are covered up to the extracted data and not beyond it.
"""

import json
from collections.abc import Mapping
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import override

import pytest

from app import settings
from app.adapters.browser import BrowserError
from app.adapters.browser import ImplementsBrowser
from app.adapters.browser import RenderedPage
from app.adapters.http import HttpError
from app.adapters.http import HttpResponse
from app.adapters.http import ImplementsHttp
from app.context import ImplementsSourceAdapter
from app.models import BlueskyConfig
from app.models import Comment
from app.models import Engagement
from app.models import HackerNewsConfig
from app.models import ItemKind
from app.models import Language
from app.models import RedditConfig
from app.models import RssConfig
from app.models import SourceConfig
from app.models import SourceItem
from app.models import XConfig
from app.models import XiaohongshuConfig
from app.models import YoutubeConfig
from app.result import OnSuccess
from app.sources import normalise
from app.sources import x
from app.sources import xiaohongshu
from app.sources._common import FetchError
from app.sources.bluesky import BlueskyAdapter
from app.sources.bluesky import post_url
from app.sources.hn import HackerNewsAdapter
from app.sources.reddit import RedditAdapter
from app.sources.x import XAdapter
from app.sources.xiaohongshu import XiaohongshuAdapter
from app.sources.youtube import YoutubeAdapter
from tests.fakes.http import TableHttp
from tests.fakes.http import response
from tests.fakes.world import START
from tests.unit.sources.conftest import fetch_now
from tests.unit.sources.conftest import light_context
from tests.unit.sources.conftest import make_source

HN = "https://hn.algolia.com/api/v1"
HN_FRONT = f"{HN}/search?tags=front_page"
BSKY = "https://public.api.bsky.app/xrpc"
BSKY_AUTHOR = f"{BSKY}/app.bsky.feed.getAuthorFeed?actor=ada.example.com&limit=30"
REDDIT_FEED = "https://www.reddit.com/r/LocalLLaMA/top/.rss?t=day&limit=15"
YOUTUBE_FEED = "https://www.youtube.com/feeds/videos.xml?channel_id=UC123"
NOTE_ID = "0123456789abcdef01234567"


def fetch(
    adapter: ImplementsSourceAdapter,
    config: SourceConfig,
    http: ImplementsHttp,
    *,
    browser: ImplementsBrowser | None = None,
) -> list[SourceItem] | FetchError:
    assert isinstance(http, TableHttp | SequenceHttp)
    ctx = light_context(http, browser=browser)  # type: ignore[arg-type]
    fetched = fetch_now(adapter, ctx, make_source(config))
    assert isinstance(fetched, list | FetchError)

    return fetched


def served(url: str, body: object, *, status: int = 200) -> TableHttp:
    http = TableHttp()
    text = body if isinstance(body, str) else json.dumps(body)
    http.serve(url, response(url, text, status=status))

    return http


class SequenceHttp(ImplementsHttp):
    """Answers each GET with the next reply of a list, for the adapters that ask the
    same address twice."""

    def __init__(self, replies: list[HttpResponse | HttpError]) -> None:
        self._replies = replies
        self.gets: list[str] = []

    @override
    async def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = settings.SOURCE_FETCH_TIMEOUT_SECONDS,
    ) -> OnSuccess[HttpResponse]:
        self.gets.append(url)

        return self._replies.pop(0)

    @override
    async def post_json(
        self,
        url: str,
        payload: object,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = settings.SOURCE_FETCH_TIMEOUT_SECONDS,
    ) -> OnSuccess[HttpResponse]:
        return HttpError.NETWORK

    @override
    async def close(self) -> None:
        return None


class ScriptedBrowser(ImplementsBrowser):
    """Returns a rendered page per address; an address not in the table fails to
    load. Records what was asked for."""

    def __init__(self, pages: dict[str, RenderedPage | BrowserError]) -> None:
        self._pages = pages
        self.rendered: list[tuple[str, str, int]] = []

    @override
    async def render(
        self,
        url: str,
        *,
        cookie_header: str,
        script: str | None = None,
        scrolls: int = 0,
    ) -> OnSuccess[RenderedPage]:
        self.rendered.append((url, cookie_header, scrolls))

        return self._pages.get(url, BrowserError.NAVIGATION)

    @override
    async def close(self) -> None:
        return None


def rendered(url: str, extracted: object, *, html: str = "<p>ok</p>") -> RenderedPage:
    return RenderedPage(url=url, final_url=url, html=html, extracted=extracted)


class TestHackerNews:
    FRONT = HackerNewsConfig(mode="front", min_points=10, comment_limit=0)

    @staticmethod
    def hit(**changes: object) -> dict[str, object]:
        return {
            "objectID": "101",
            "title": "A new model",
            "url": "https://lab.example.com/model/?utm_source=hn",
            "author": "ada",
            "points": 50,
            "num_comments": 7,
            "created_at": "2026-11-02T08:00:00Z",
            "story_text": "<p>Details</p>",
            **changes,
        }

    def test_a_story_becomes_a_discussion_item_that_points_at_the_article(self) -> None:
        fetched = fetch(
            HackerNewsAdapter(), self.FRONT, served(HN_FRONT, {"hits": [self.hit()]})
        )

        assert isinstance(fetched, list)
        (item,) = fetched

        assert item.kind is ItemKind.DISCUSSION
        assert item.url == "https://news.ycombinator.com/item?id=101"
        assert item.canonical_url == "https://lab.example.com/model"
        assert item.id == normalise.item_id_for("https://lab.example.com/model")
        assert item.title == "A new model"
        assert item.author == "ada"
        assert item.text == "Details"
        assert item.published_at == datetime(2026, 11, 2, 8, tzinfo=UTC)
        assert item.engagement == Engagement(score=50, comments=7)
        assert item.comments == ()

    @pytest.mark.parametrize("url", [None, ""])
    def test_a_story_without_an_article_is_its_own_canonical_page(
        self, url: str | None
    ) -> None:
        http = served(HN_FRONT, {"hits": [self.hit(url=url)]})
        fetched = fetch(HackerNewsAdapter(), self.FRONT, http)
        assert isinstance(fetched, list)

        assert fetched[0].canonical_url == "https://news.ycombinator.com/item?id=101"

    def test_stories_under_the_minimum_points_or_without_a_title_are_skipped(
        self,
    ) -> None:
        hits = [
            self.hit(objectID="1", points=9),
            self.hit(objectID="2", points=10, url="https://a.example.com/2"),
            self.hit(objectID="3", points=None),
            self.hit(objectID="4", title="  "),
            self.hit(objectID="5", title=None),
            self.hit(objectID="6", url="ftp://files.example.com/x"),
        ]

        fetched = fetch(
            HackerNewsAdapter(), self.FRONT, served(HN_FRONT, {"hits": hits})
        )

        assert isinstance(fetched, list)

        assert [item.url[-1] for item in fetched] == ["2"]

    def test_missing_counts_are_zero_and_a_missing_date_is_now(self) -> None:
        config = HackerNewsConfig(mode="front", min_points=0, comment_limit=0)
        hit = self.hit(points=None, num_comments=None, created_at=None)
        fetched = fetch(HackerNewsAdapter(), config, served(HN_FRONT, {"hits": [hit]}))
        assert isinstance(fetched, list)

        assert fetched[0].engagement == Engagement(score=0, comments=0)
        assert fetched[0].published_at == START

    def test_a_search_asks_for_the_query_and_the_points_filter(self) -> None:
        config = HackerNewsConfig(
            mode="search", query=" open ran & 6g ", min_points=20, comment_limit=0
        )

        url = (
            f"{HN}/search_by_date?query=open%20ran%20%26%206g&tags=story"
            "&numericFilters=points%3E20"
        )

        http = served(url, {"hits": []})

        assert fetch(HackerNewsAdapter(), config, http) == []
        assert http.gets == [url]

    @pytest.mark.parametrize("query", [None, "", "   "])
    def test_a_search_without_a_query_is_not_configured(
        self, query: str | None
    ) -> None:
        config = HackerNewsConfig(
            mode="search", query=query, min_points=0, comment_limit=0
        )

        http = TableHttp()

        assert fetch(HackerNewsAdapter(), config, http) is FetchError.NOT_CONFIGURED
        assert http.gets == []

    def test_the_best_comments_are_attached_up_to_the_limit(self) -> None:
        config = HackerNewsConfig(mode="front", min_points=0, comment_limit=2)
        http = served(HN_FRONT, {"hits": [self.hit()]})

        http.serve(
            f"{HN}/items/101",
            json.dumps(
                {
                    "children": [
                        {"id": 1, "author": "a", "text": "<p>low</p>", "points": 1},
                        {"id": 2, "author": "b", "text": "top", "points": 9},
                        {"id": 3, "text": "", "points": 99},
                        {"id": 4, "text": "by replies", "children": [{}, {}, {}]},
                        {"id": 5, "text": None, "points": 50},
                    ]
                }
            ),
        )

        fetched = fetch(HackerNewsAdapter(), config, http)
        assert isinstance(fetched, list)

        assert fetched[0].comments == (
            Comment(
                id="2",
                author="b",
                text="top",
                score=9,
                url="https://news.ycombinator.com/item?id=2",
            ),
            Comment(
                id="4",
                author=None,
                text="by replies",
                score=None,
                url="https://news.ycombinator.com/item?id=4",
            ),
        )

    def test_no_comment_request_is_made_when_the_limit_is_zero(self) -> None:
        http = served(HN_FRONT, {"hits": [self.hit()]})

        fetch(HackerNewsAdapter(), self.FRONT, http)

        assert http.gets == [HN_FRONT]

    @pytest.mark.parametrize(
        "comments_reply",
        [
            HttpError.TIMEOUT,
            response(f"{HN}/items/101", "{}", status=500),
            response(f"{HN}/items/101", "not json"),
            response(f"{HN}/items/101", '{"children": "none"}'),
        ],
    )
    def test_a_failed_comment_request_keeps_the_story(
        self, comments_reply: HttpResponse | HttpError
    ) -> None:
        config = HackerNewsConfig(mode="front", min_points=0, comment_limit=3)
        http = served(HN_FRONT, {"hits": [self.hit()]})
        http.serve(f"{HN}/items/101", comments_reply)
        fetched = fetch(HackerNewsAdapter(), config, http)
        assert isinstance(fetched, list)

        assert [item.comments for item in fetched] == [()]

    @pytest.mark.parametrize(
        ("http", "error"),
        [
            (served(HN_FRONT, {"hits": []}, status=503), FetchError.FETCH_FAILED),
            (TableHttp(), FetchError.FETCH_FAILED),
            (served(HN_FRONT, "<html>"), FetchError.PARSE_FAILED),
            (served(HN_FRONT, {"results": []}), FetchError.PARSE_FAILED),
            (served(HN_FRONT, {"hits": [{"title": "no id"}]}), FetchError.PARSE_FAILED),
        ],
    )
    def test_failures_are_error_values(
        self, http: TableHttp, error: FetchError
    ) -> None:
        assert fetch(HackerNewsAdapter(), self.FRONT, http) is error

    def test_another_kind_of_source_is_unsupported(self) -> None:
        config = RssConfig(url="https://a.example.com/feed")

        assert fetch(HackerNewsAdapter(), config, TableHttp()) is FetchError.UNSUPPORTED
        assert HackerNewsAdapter().kind == "hn"


class TestBluesky:
    AUTHOR = BlueskyConfig(mode="author", handle=" ada.example.com ")

    @staticmethod
    def post(**changes: object) -> dict[str, object]:
        entry: dict[str, object] = {
            "post": {
                "uri": "at://did:plc:abc/app.bsky.feed.post/3kabc",
                "author": {"handle": "ada.example.com", "displayName": " Ada L. "},
                "record": {
                    "text": " First line\nsecond ",
                    "createdAt": "2026-11-02T08:00:00Z",
                },
                "likeCount": 5,
                "replyCount": 2,
                "repostCount": 1,
            }
        }

        post = entry["post"]
        assert isinstance(post, dict)
        post.update(changes)

        return entry

    def test_a_post_becomes_a_commentary_item(self) -> None:
        http = served(BSKY_AUTHOR, {"feed": [self.post()]})
        fetched = fetch(BlueskyAdapter(), self.AUTHOR, http)
        assert isinstance(fetched, list)
        (item,) = fetched

        assert item.kind is ItemKind.COMMENTARY
        assert item.url == "https://bsky.app/profile/ada.example.com/post/3kabc"
        assert item.title == "First line"
        assert item.text == "First line\nsecond"
        assert item.author == "Ada L."
        assert item.published_at == datetime(2026, 11, 2, 8, tzinfo=UTC)
        assert item.engagement == Engagement(likes=5, comments=2, shares=1)
        assert http.gets == [BSKY_AUTHOR]

    def test_the_handle_is_the_author_without_a_display_name(self) -> None:
        entry = self.post(author={"handle": "ada.example.com", "displayName": "  "})

        fetched = fetch(
            BlueskyAdapter(), self.AUTHOR, served(BSKY_AUTHOR, {"feed": [entry]})
        )

        assert isinstance(fetched, list)

        assert fetched[0].author == "ada.example.com"

    def test_a_linked_page_is_added_to_the_text(self) -> None:
        entry = self.post(
            record={"text": ""},
            embed={"external": {"uri": "https://lab.example.com/paper"}},
            likeCount=None,
        )

        fetched = fetch(
            BlueskyAdapter(), self.AUTHOR, served(BSKY_AUTHOR, {"feed": [entry]})
        )

        assert isinstance(fetched, list)

        assert fetched[0].text == "https://lab.example.com/paper"
        assert fetched[0].published_at == START
        assert fetched[0].engagement == Engagement(likes=0, comments=2, shares=1)

    def test_a_linked_page_follows_the_words_of_the_post_on_its_own_line(self) -> None:
        entry = self.post(embed={"external": {"uri": "https://lab.example.com/paper"}})

        fetched = fetch(
            BlueskyAdapter(), self.AUTHOR, served(BSKY_AUTHOR, {"feed": [entry]})
        )

        assert isinstance(fetched, list)

        assert fetched[0].text == "First line\nsecond\nhttps://lab.example.com/paper"

    def test_reposts_replies_and_empty_posts_are_skipped(self) -> None:
        repost = {**self.post(), "reason": {"$type": "app.bsky.feed.defs#reasonRepost"}}
        reply = self.post(record={"text": "a reply", "reply": {"parent": {}}})
        empty = self.post(record={"text": "   "})
        kept = self.post(uri="at://did:plc:abc/app.bsky.feed.post/kept")
        http = served(BSKY_AUTHOR, {"feed": [repost, reply, empty, kept]})
        fetched = fetch(BlueskyAdapter(), self.AUTHOR, http)
        assert isinstance(fetched, list)

        assert [item.url.rsplit("/", 1)[-1] for item in fetched] == ["kept"]

    def test_a_feed_source_asks_for_the_feed(self) -> None:
        config = BlueskyConfig(
            mode="feed", feed_uri="at://did:plc:x/app.bsky.feed.generator/ai"
        )

        url = (
            f"{BSKY}/app.bsky.feed.getFeed"
            "?feed=at%3A%2F%2Fdid%3Aplc%3Ax%2Fapp.bsky.feed.generator%2Fai&limit=30"
        )

        http = served(url, {"feed": []})

        assert fetch(BlueskyAdapter(), config, http) == []
        assert http.gets == [url]

    @pytest.mark.parametrize(
        "config",
        [
            BlueskyConfig(mode="author"),
            BlueskyConfig(mode="author", handle="  "),
            BlueskyConfig(mode="feed"),
            BlueskyConfig(mode="feed", feed_uri=""),
            BlueskyConfig(mode="feed", handle="ada.example.com"),
        ],
    )
    def test_a_source_without_its_target_is_not_configured(
        self, config: BlueskyConfig
    ) -> None:
        http = TableHttp()

        assert fetch(BlueskyAdapter(), config, http) is FetchError.NOT_CONFIGURED
        assert http.gets == []

    @pytest.mark.parametrize(
        ("http", "error"),
        [
            (served(BSKY_AUTHOR, {"feed": []}, status=400), FetchError.FETCH_FAILED),
            (TableHttp(), FetchError.FETCH_FAILED),
            (served(BSKY_AUTHOR, "<html>"), FetchError.PARSE_FAILED),
            (served(BSKY_AUTHOR, {"posts": []}), FetchError.PARSE_FAILED),
            (
                served(BSKY_AUTHOR, {"feed": [{"post": {"uri": "x"}}]}),
                FetchError.PARSE_FAILED,
            ),
        ],
    )
    def test_failures_are_error_values(
        self, http: TableHttp, error: FetchError
    ) -> None:
        assert fetch(BlueskyAdapter(), self.AUTHOR, http) is error

    def test_another_kind_of_source_is_unsupported(self) -> None:
        config = RssConfig(url="https://a.example.com/feed")

        assert fetch(BlueskyAdapter(), config, TableHttp()) is FetchError.UNSUPPORTED
        assert BlueskyAdapter().kind == "bluesky"

    def test_the_post_address_uses_the_last_part_of_the_at_uri(self) -> None:
        assert post_url("ada", "at://did/app.bsky.feed.post/3k") == (
            "https://bsky.app/profile/ada/post/3k"
        )

        assert post_url("ada", "3k") == "https://bsky.app/profile/ada/post/3k"


class TestYoutube:
    CONFIG = YoutubeConfig(channel_id="UC123")
    FEED = (
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:yt="http://www.youtube.com/xml/schemas/2015" '
        'xmlns:media="http://search.yahoo.com/mrss/">'
        "<entry><yt:videoId>abc123</yt:videoId><title>A talk</title>"
        '<link rel="alternate" href="https://www.youtube.com/shorts/abc123"/>'
        "<author><name>Ada</name></author><published>2026-11-02T08:00:00+00:00</published>"
        "<media:group><media:description>What the talk covers</media:description>"
        "</media:group></entry>"
        "<entry><title>No id</title>"
        '<link rel="alternate" href="https://www.youtube.com/watch?v=zzz"/></entry>'
        "<entry><title>Nothing</title></entry>"
        "</feed>"
    )

    def test_a_video_becomes_a_commentary_item_at_its_watch_address(self) -> None:
        http = served(YOUTUBE_FEED, self.FEED)
        fetched = fetch(YoutubeAdapter(), self.CONFIG, http)
        assert isinstance(fetched, list)

        assert [(item.url, item.title) for item in fetched] == [
            ("https://www.youtube.com/watch?v=abc123", "A talk"),
            ("https://www.youtube.com/watch?v=zzz", "No id"),
        ]

        first = fetched[0]
        assert first.kind is ItemKind.COMMENTARY
        assert first.author == "Ada"
        assert first.tags == ("video",)
        assert first.text == "What the talk covers"
        assert first.published_at == datetime(2026, 11, 2, 8, tzinfo=UTC)
        assert http.gets == [YOUTUBE_FEED]

    def test_the_channel_id_is_escaped_in_the_address(self) -> None:
        url = "https://www.youtube.com/feeds/videos.xml?channel_id=a%26b%2Fc"
        http = served(url, '<feed xmlns="http://www.w3.org/2005/Atom"></feed>')

        assert fetch(YoutubeAdapter(), YoutubeConfig(channel_id="a&b/c"), http) == []

    @pytest.mark.parametrize(
        ("http", "error"),
        [
            (served(YOUTUBE_FEED, "", status=404), FetchError.FETCH_FAILED),
            (TableHttp(), FetchError.FETCH_FAILED),
            (served(YOUTUBE_FEED, "<html>gone</html>"), FetchError.PARSE_FAILED),
        ],
    )
    def test_failures_are_error_values(
        self, http: TableHttp, error: FetchError
    ) -> None:
        assert fetch(YoutubeAdapter(), self.CONFIG, http) is error

    def test_another_kind_of_source_is_unsupported(self) -> None:
        config = RssConfig(url="https://a.example.com/feed")

        assert fetch(YoutubeAdapter(), config, TableHttp()) is FetchError.UNSUPPORTED
        assert YoutubeAdapter().kind == "youtube"


class TestReddit:
    CONFIG = RedditConfig(subreddit="LocalLLaMA", sort="top", limit=15)
    THREAD = "https://www.reddit.com/r/LocalLLaMA/comments/1abc/a_post/"

    @classmethod
    def feed(cls, content: str) -> str:
        escaped = (
            content.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )

        return (
            '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
            "<author><name>/u/ada</name></author>"
            f'<content type="html">{escaped}</content>'
            f'<link href="{cls.THREAD}"/><updated>2026-11-02T08:00:00+00:00</updated>'
            "<title>A post</title></entry></feed>"
        )

    @staticmethod
    def sleeper() -> tuple[list[float], RedditAdapter]:
        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)

        return slept, RedditAdapter(sleep=sleep)

    def test_a_link_post_points_at_the_linked_page(self) -> None:
        content = (
            '<p>Body text</p> submitted by <a href="https://www.reddit.com/user/ada"> '
            '/u/ada </a> <span><a href="https://lab.example.com/paper?a=1&amp;b=2">[link]</a>'
            f'</span> <span><a href="{self.THREAD}">[comments]</a></span>'
        )

        fetched = fetch(
            RedditAdapter(), self.CONFIG, served(REDDIT_FEED, self.feed(content))
        )

        assert isinstance(fetched, list)
        (item,) = fetched

        assert item.kind is ItemKind.DISCUSSION
        assert item.url == self.THREAD
        assert item.canonical_url == "https://lab.example.com/paper?a=1&b=2"
        assert item.author == "ada"
        assert item.title == "A post"
        assert item.text == "Body text"
        assert item.published_at == datetime(2026, 11, 2, 8, tzinfo=UTC)

    def test_a_self_post_is_its_own_canonical_page(self) -> None:
        content = f'<p>Question</p> <a href="{self.THREAD}">[link]</a>'

        fetched = fetch(
            RedditAdapter(), self.CONFIG, served(REDDIT_FEED, self.feed(content))
        )

        assert isinstance(fetched, list)

        assert fetched[0].canonical_url == self.THREAD.rstrip("/")

    def test_a_post_without_a_link_anchor_is_its_own_canonical_page(self) -> None:
        fetched = fetch(
            RedditAdapter(), self.CONFIG, served(REDDIT_FEED, self.feed("<p>x</p>"))
        )

        assert isinstance(fetched, list)

        assert fetched[0].canonical_url == self.THREAD.rstrip("/")

    @pytest.mark.parametrize(
        ("http", "error"),
        [
            (served(REDDIT_FEED, "", status=403), FetchError.FETCH_FAILED),
            (TableHttp(), FetchError.FETCH_FAILED),
            (served(REDDIT_FEED, "<html>blocked</html>"), FetchError.PARSE_FAILED),
        ],
    )
    def test_failures_are_error_values(
        self, http: TableHttp, error: FetchError
    ) -> None:
        assert fetch(RedditAdapter(), self.CONFIG, http) is error

    def test_another_kind_of_source_is_unsupported(self) -> None:
        config = RssConfig(url="https://a.example.com/feed")

        assert fetch(RedditAdapter(), config, TableHttp()) is FetchError.UNSUPPORTED
        assert RedditAdapter().kind == "reddit"

    def test_a_429_is_retried_once_after_the_announced_wait(self) -> None:
        slept, adapter = self.sleeper()

        limited = response(
            REDDIT_FEED,
            "",
            status=429,
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "30"},
        )

        http = SequenceHttp([limited, response(REDDIT_FEED, self.feed("<p>x</p>"))])
        fetched = fetch(adapter, self.CONFIG, http)

        assert isinstance(fetched, list)
        assert len(fetched) == 1
        assert slept == [31.0]
        assert http.gets == [REDDIT_FEED, REDDIT_FEED]

    def test_a_second_429_is_a_fetch_failure(self) -> None:
        slept, adapter = self.sleeper()
        limited = response(REDDIT_FEED, "", status=429)
        http = SequenceHttp([limited, limited])

        assert fetch(adapter, self.CONFIG, http) is FetchError.FETCH_FAILED
        assert slept == []

    @pytest.mark.parametrize(
        ("reset", "given_up"),
        [("104", False), ("105", True), ("500", True)],
    )
    def test_a_wait_beyond_the_deadline_of_the_source_gives_up_at_once(
        self, reset: str, given_up: bool
    ) -> None:
        """The budget is the source deadline less one request, 105 s here; the wait
        is the announced reset plus one second, capped at 121 s."""

        slept, adapter = self.sleeper()

        limited = response(
            REDDIT_FEED,
            "",
            status=429,
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset},
        )

        http = SequenceHttp([limited, response(REDDIT_FEED, self.feed("<p>x</p>"))])
        fetched = fetch(adapter, self.CONFIG, http)

        assert (fetched is FetchError.RATE_LIMITED) is given_up
        assert slept == ([] if given_up else [float(reset) + 1.0])

    def test_the_next_fetch_waits_for_the_window_the_last_reply_announced(self) -> None:
        slept, adapter = self.sleeper()

        last_allowed = response(
            REDDIT_FEED,
            self.feed("<p>x</p>"),
            headers={"x-ratelimit-remaining": "0.0", "x-ratelimit-reset": "12"},
        )

        plenty_left = response(
            REDDIT_FEED,
            self.feed("<p>x</p>"),
            headers={"x-ratelimit-remaining": "1", "x-ratelimit-reset": "12"},
        )

        http = SequenceHttp([last_allowed, plenty_left, plenty_left])
        ctx = light_context(TableHttp())
        ctx._http = http
        source = make_source(self.CONFIG)

        for _ in range(3):
            fetch_now(adapter, ctx, source)

        assert slept == [13.0]

    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"x-ratelimit-remaining": "0"},
            {"x-ratelimit-reset": "30"},
            {"x-ratelimit-remaining": "none", "x-ratelimit-reset": "30"},
        ],
    )
    def test_incomplete_rate_limit_headers_mean_no_wait(
        self, headers: dict[str, str]
    ) -> None:
        slept, adapter = self.sleeper()
        reply = response(REDDIT_FEED, self.feed("<p>x</p>"), headers=headers)
        http = SequenceHttp([reply, reply])
        ctx = light_context(TableHttp())
        ctx._http = http
        source = make_source(self.CONFIG)

        fetch_now(adapter, ctx, source)
        fetch_now(adapter, ctx, source)

        assert slept == []


class TestX:
    HOME = XConfig(mode="home")

    @staticmethod
    def card(**changes: object) -> dict[str, object]:
        return {
            "id": "1790000000000000001",
            "handle": "ada_l",
            "author": " Ada L. ",
            "text": "\nFirst line of the post\nsecond line",
            "time": "2026-11-02T08:00:00.000Z",
            "group_label": "12 replies, 3 reposts, 45 likes, 900 views",
            **changes,
        }

    def browser(self, extracted: object, *, html: str = "<p>ok</p>") -> ScriptedBrowser:
        return ScriptedBrowser(
            {"https://x.com/home": rendered("https://x.com/home", extracted, html=html)}
        )

    def test_a_tweet_becomes_a_commentary_item(self) -> None:
        browser = self.browser([self.card()])

        fetched = fetch(
            XAdapter(cookie="auth=1"), self.HOME, TableHttp(), browser=browser
        )

        assert isinstance(fetched, list)
        (item,) = fetched

        assert item.kind is ItemKind.COMMENTARY
        assert item.url == "https://x.com/ada_l/status/1790000000000000001"
        assert item.title == "First line of the post"
        assert item.text == "First line of the post\nsecond line"
        assert item.author == "Ada L."
        assert item.published_at == datetime(2026, 11, 2, 8, tzinfo=UTC)
        assert item.engagement == Engagement(likes=45, comments=12, shares=3)
        assert browser.rendered == [("https://x.com/home", "auth=1", 3)]

    def test_button_labels_take_precedence_over_the_group_label(self) -> None:
        card = x._TweetCard.model_validate(
            self.card(
                reply_label="1 reply", repost_label="2 reposts", like_label="1.5K likes"
            )
        )

        assert x._engagement_of(card) == Engagement(likes=1_500, comments=1, shares=2)

    def test_a_tweet_without_text_or_name_gets_a_title_and_author_from_the_handle(
        self,
    ) -> None:
        browser = self.browser(
            [self.card(text="  ", author=None, time=None, group_label=None)]
        )

        fetched = fetch(
            XAdapter(cookie="auth=1"), self.HOME, TableHttp(), browser=browser
        )

        assert isinstance(fetched, list)
        (item,) = fetched

        assert item.title == "Post by @ada_l"
        assert item.author == "@ada_l"
        assert item.text == ""
        assert item.published_at == START
        assert item.engagement == Engagement()
        assert item.language is Language.EN

    def test_the_title_is_cut_at_80_characters(self) -> None:
        browser = self.browser([self.card(text="y" * 81)])

        fetched = fetch(
            XAdapter(cookie="auth=1"), self.HOME, TableHttp(), browser=browser
        )

        assert isinstance(fetched, list)

        assert fetched[0].title == "y" * 80

    def test_cards_with_a_bad_handle_or_id_and_repeats_are_dropped(self) -> None:
        cards = [
            x._TweetCard(id="1", handle="ada"),
            x._TweetCard(id="1", handle="ada"),
            x._TweetCard(id="abc", handle="ada"),
            x._TweetCard(id="2", handle="has space"),
            x._TweetCard(id="3", handle="a" * 16),
            x._TweetCard(id="4", handle="a" * 15),
        ]

        assert [card.id for card in x._select_cards(cards)] == ["1", "4"]

    def test_at_most_the_item_limit_of_cards_is_kept(self) -> None:
        cards = [x._TweetCard(id=str(n), handle="ada") for n in range(1, 60)]

        assert len(x._select_cards(cards)) == settings.MAX_ITEMS_PER_SOURCE

    @pytest.mark.parametrize(
        ("config", "url"),
        [
            (XConfig(mode="home"), "https://x.com/home"),
            (XConfig(mode="user", handle=" @ada_l "), "https://x.com/ada_l"),
            (XConfig(mode="user", handle="a/b"), "https://x.com/a%2Fb"),
            (XConfig(mode="user", handle="@"), FetchError.NOT_CONFIGURED),
            (XConfig(mode="user", handle="  "), FetchError.NOT_CONFIGURED),
            (XConfig(mode="user"), FetchError.NOT_CONFIGURED),
        ],
    )
    def test_the_timeline_address(self, config: XConfig, url: str | FetchError) -> None:
        assert x._timeline_url_for(config) == url

    @pytest.mark.parametrize(
        ("cookie", "with_browser"), [("", True), ("auth=1", False), ("", False)]
    )
    def test_without_a_cookie_or_a_browser_the_source_is_not_configured(
        self, cookie: str, with_browser: bool
    ) -> None:
        browser = self.browser([self.card()]) if with_browser else None

        fetched = fetch(
            XAdapter(cookie=cookie), self.HOME, TableHttp(), browser=browser
        )

        assert fetched is FetchError.NOT_CONFIGURED

    @pytest.mark.parametrize(
        ("browser", "error"),
        [
            (ScriptedBrowser({}), FetchError.FETCH_FAILED),
            (
                ScriptedBrowser({"https://x.com/home": BrowserError.TIMEOUT}),
                FetchError.FETCH_FAILED,
            ),
            (
                ScriptedBrowser(
                    {
                        "https://x.com/home": rendered(
                            "https://x.com/home", {"not": "a list"}
                        )
                    }
                ),
                FetchError.PARSE_FAILED,
            ),
            (
                ScriptedBrowser(
                    {
                        "https://x.com/home": rendered(
                            "https://x.com/home", [], html="<h1>Sign in to X</h1>"
                        )
                    }
                ),
                FetchError.BLOCKED,
            ),
            (
                ScriptedBrowser(
                    {
                        "https://x.com/home": RenderedPage(
                            url="https://x.com/home",
                            final_url="https://x.com/i/flow/login",
                            html="",
                            extracted=[{"id": "1", "handle": "ada"}],
                        )
                    }
                ),
                FetchError.BLOCKED,
            ),
        ],
    )
    def test_failures_are_error_values(
        self, browser: ScriptedBrowser, error: FetchError
    ) -> None:
        fetched = fetch(
            XAdapter(cookie="auth=1"), self.HOME, TableHttp(), browser=browser
        )

        assert fetched is error

    def test_wall_words_in_a_page_that_gave_tweets_do_not_block_it(self) -> None:
        """A post may talk about signing in; the page counts as a wall only when
        nothing was extracted from it."""

        browser = self.browser([self.card()], html="<p>How to sign in to X</p>")

        fetched = fetch(
            XAdapter(cookie="auth=1"), self.HOME, TableHttp(), browser=browser
        )

        assert isinstance(fetched, list)

        assert [item.title for item in fetched] == ["First line of the post"]

    def test_an_empty_timeline_is_an_empty_list(self) -> None:
        fetched = fetch(
            XAdapter(cookie="auth=1"), self.HOME, TableHttp(), browser=self.browser([])
        )

        assert fetched == []

    def test_another_kind_of_source_is_unsupported(self) -> None:
        config = RssConfig(url="https://a.example.com/feed")

        fetched = fetch(
            XAdapter(cookie="auth=1"), config, TableHttp(), browser=self.browser([])
        )

        assert fetched is FetchError.UNSUPPORTED
        assert XAdapter(cookie="").kind == "x"


class TestXiaohongshu:
    FOLLOWING = XiaohongshuConfig(mode="following", comment_limit=2)
    FEED_URL = "https://www.xiaohongshu.com/explore?channel_id=homefeed.follow"
    NOTE_URL = f"https://www.xiaohongshu.com/explore/{NOTE_ID}?xsec_token=t"

    @classmethod
    def note(cls, **changes: object) -> dict[str, object]:
        return {
            "note_id": NOTE_ID,
            "url": cls.NOTE_URL,
            "title": "卡片标题",
            "author": "卡片作者",
            "likes": "1.2万",
            "published_at": 1_793_606_400_000,
            **changes,
        }

    def browser(self, detail: object, **note: object) -> ScriptedBrowser:
        return ScriptedBrowser(
            {
                self.FEED_URL: rendered(self.FEED_URL, [self.note(**note)]),
                self.NOTE_URL: rendered(self.NOTE_URL, detail),
            }
        )

    def test_a_note_takes_its_fields_from_the_note_page(self) -> None:
        detail = {
            "title": " 详情标题 ",
            "desc": "正文第一行\n第二行",
            "author": "详情作者",
            "time": "2026-11-02T08:00:00Z",
            "likes": "3,400",
            "comment_count": "12",
            "comments": [
                {"id": "c1", "author": "甲", "text": "少", "likes": "2"},
                {"id": 7, "author": " ", "text": "多", "likes": "1.5k"},
                {"text": "   "},
                {"text": "无赞"},
            ],
        }

        browser = self.browser(detail)

        fetched = fetch(
            XiaohongshuAdapter(cookie="web_session=1"),
            self.FOLLOWING,
            TableHttp(),
            browser=browser,
        )

        assert isinstance(fetched, list)
        (item,) = fetched

        assert item.kind is ItemKind.COMMENTARY
        assert item.url == self.NOTE_URL
        assert item.canonical_url == f"https://www.xiaohongshu.com/explore/{NOTE_ID}"
        assert item.title == "详情标题"
        assert item.text == "正文第一行\n第二行"
        assert item.author == "详情作者"
        assert item.language is Language.ZH
        assert item.published_at == datetime(2026, 11, 2, 8, tzinfo=UTC)
        assert item.engagement == Engagement(likes=3_400, comments=12)

        assert item.comments == (
            Comment(id="7", author=None, text="多", score=1_500),
            Comment(id="c1", author="甲", text="少", score=2),
        )

        assert browser.rendered == [
            (self.FEED_URL, "web_session=1", 3),
            (self.NOTE_URL, "web_session=1", 0),
        ]

    @pytest.mark.parametrize(
        "note_page",
        [
            BrowserError.TIMEOUT,
            rendered(NOTE_URL, None),
            rendered(NOTE_URL, {"comments": "wrong shape"}),
            rendered(NOTE_URL, {"likes": "9"}, html="<p>请完成验证</p>"),
        ],
    )
    def test_the_feed_card_is_used_when_the_note_page_gives_nothing(
        self, note_page: RenderedPage | BrowserError
    ) -> None:
        browser = ScriptedBrowser(
            {
                self.FEED_URL: rendered(self.FEED_URL, [self.note()]),
                self.NOTE_URL: note_page,
            }
        )

        fetched = fetch(
            XiaohongshuAdapter(cookie="web_session=1"),
            self.FOLLOWING,
            TableHttp(),
            browser=browser,
        )

        assert isinstance(fetched, list)
        (item,) = fetched

        assert item.title == "卡片标题"
        assert item.author == "卡片作者"
        assert item.text == ""
        assert item.engagement == Engagement(likes=12_000, comments=None)
        assert item.published_at == START + timedelta(hours=-1)
        assert item.comments == ()

    @pytest.mark.parametrize(
        ("detail", "card_title", "title"),
        [
            ({"title": "详情"}, "卡片", "详情"),
            ({"desc": "正文\n第二行"}, "卡片", "卡片"),
            ({"desc": "正" * 81 + "\n第二行"}, None, "正" * 80),
            ({}, " ", NOTE_ID),
        ],
    )
    def test_the_title_falls_back_from_note_to_card_to_text_to_id(
        self, detail: dict[str, object], card_title: str | None, title: str
    ) -> None:
        fetched = fetch(
            XiaohongshuAdapter(cookie="web_session=1"),
            self.FOLLOWING,
            TableHttp(),
            browser=self.browser(detail, title=card_title),
        )

        assert isinstance(fetched, list)

        assert fetched[0].title == title

    def test_the_date_on_the_note_page_wins_over_the_date_on_the_card(self) -> None:
        fetched = fetch(
            XiaohongshuAdapter(cookie="web_session=1"),
            self.FOLLOWING,
            TableHttp(),
            browser=self.browser({"time": "2026-10-30T12:00:00Z"}),
        )

        assert isinstance(fetched, list)

        assert fetched[0].published_at == datetime(2026, 10, 30, 12, tzinfo=UTC)

    def test_a_comment_without_likes_ranks_below_one_with_a_single_like(self) -> None:
        detail = xiaohongshu._NoteDetail.model_validate(
            {
                "comments": [
                    {"text": "none"},
                    {"text": "zero", "likes": 0},
                    {"text": "one", "likes": 1},
                ]
            }
        )

        assert [
            comment.text for comment in xiaohongshu._select_comments(detail, 1)
        ] == ["one"]

    def test_comments_are_ranked_by_likes_and_cut_to_the_limit(self) -> None:
        detail = xiaohongshu._NoteDetail.model_validate(
            {
                "comments": [
                    {"text": "a", "likes": 1},
                    {"text": "b", "likes": "3"},
                    {"text": "c", "likes": 2},
                    {"text": None, "likes": 9},
                ]
            }
        )

        assert [
            (comment.id, comment.text, comment.score)
            for comment in xiaohongshu._select_comments(detail, 2)
        ] == [("comment-1", "b", 3), ("comment-2", "c", 2)]

        assert xiaohongshu._select_comments(detail, 0) == []

    def test_notes_without_a_note_address_or_id_and_repeats_are_dropped(self) -> None:
        make = xiaohongshu._FeedNote

        notes = [
            make(note_id=NOTE_ID, url=f"https://www.xiaohongshu.com/explore/{NOTE_ID}"),
            make(note_id=NOTE_ID, url=f"https://www.xiaohongshu.com/explore/{NOTE_ID}"),
            make(note_id="short", url="https://www.xiaohongshu.com/user/profile/1"),
            make(note_id="f" * 24, url="https://www.xiaohongshu.com/discovery/item/x"),
            make(
                note_id="other", url=f"https://www.xiaohongshu.com/explore/{'a' * 24}"
            ),
        ]

        assert [note.note_id for note in xiaohongshu._select_notes(notes)] == [
            NOTE_ID,
            "f" * 24,
            "other",
        ]

    def test_at_most_twenty_notes_are_kept(self) -> None:
        notes = [
            xiaohongshu._FeedNote(
                note_id=f"{n:024x}", url=f"https://www.xiaohongshu.com/explore/{n:024x}"
            )
            for n in range(30)
        ]

        assert len(xiaohongshu._select_notes(notes)) == 20

    @pytest.mark.parametrize(
        ("config", "url"),
        [
            (XiaohongshuConfig(mode="following", comment_limit=0), FEED_URL),
            (
                XiaohongshuConfig(mode="user", user_id=" u/1 ", comment_limit=0),
                "https://www.xiaohongshu.com/user/profile/u%2F1",
            ),
            (
                XiaohongshuConfig(mode="user", user_id=" ", comment_limit=0),
                FetchError.NOT_CONFIGURED,
            ),
            (
                XiaohongshuConfig(mode="user", comment_limit=0),
                FetchError.NOT_CONFIGURED,
            ),
        ],
    )
    def test_the_feed_address(
        self, config: XiaohongshuConfig, url: str | FetchError
    ) -> None:
        assert xiaohongshu._feed_url_for(config) == url

    @pytest.mark.parametrize(
        ("cookie", "with_browser"), [("", True), ("web_session=1", False)]
    )
    def test_without_a_cookie_or_a_browser_the_source_is_not_configured(
        self, cookie: str, with_browser: bool
    ) -> None:
        browser = self.browser({}) if with_browser else None

        fetched = fetch(
            XiaohongshuAdapter(cookie=cookie),
            self.FOLLOWING,
            TableHttp(),
            browser=browser,
        )

        assert fetched is FetchError.NOT_CONFIGURED

    @pytest.mark.parametrize(
        ("feed_page", "error"),
        [
            (BrowserError.NAVIGATION, FetchError.FETCH_FAILED),
            (rendered(FEED_URL, "not a list"), FetchError.PARSE_FAILED),
            (rendered(FEED_URL, [], html="<p>扫码登录</p>"), FetchError.BLOCKED),
            (rendered(FEED_URL, None, html="<p>captcha</p>"), FetchError.BLOCKED),
        ],
    )
    def test_failures_are_error_values(
        self, feed_page: RenderedPage | BrowserError, error: FetchError
    ) -> None:
        browser = ScriptedBrowser({self.FEED_URL: feed_page})

        fetched = fetch(
            XiaohongshuAdapter(cookie="web_session=1"),
            self.FOLLOWING,
            TableHttp(),
            browser=browser,
        )

        assert fetched is error

    def test_another_kind_of_source_is_unsupported(self) -> None:
        config = RssConfig(url="https://a.example.com/feed")

        fetched = fetch(
            XiaohongshuAdapter(cookie="web_session=1"),
            config,
            TableHttp(),
            browser=self.browser({}),
        )

        assert fetched is FetchError.UNSUPPORTED
        assert XiaohongshuAdapter(cookie="").kind == "xiaohongshu"
