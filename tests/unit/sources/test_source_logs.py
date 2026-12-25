"""The warnings of the Hacker News, X and Xiaohongshu adapters.

Each of these adapters keeps going when part of what it reads is unusable: a story
is kept without its comments, a note is built from its feed card when its page does
not load. The item that comes out does not show that something was lost, so the
warning is the only trace, and for Xiaohongshu it is how the operator learns that
the cookie has expired. The tests compare each record with the contract in
`tests/contracts/log_records.py`."""

import json

import pytest

from app.adapters.browser import BrowserError
from app.adapters.browser import RenderedPage
from app.adapters.http import HttpError
from app.adapters.http import HttpResponse
from app.context import ImplementsSourceAdapter
from app.models import BlueskyConfig
from app.models import HackerNewsConfig
from app.models import RedditConfig
from app.models import RssConfig
from app.models import SourceConfig
from app.models import XConfig
from app.models import XiaohongshuConfig
from app.models import YoutubeConfig
from app.sources import normalise
from app.sources import x
from app.sources._common import FetchError
from app.sources.bluesky import BlueskyAdapter
from app.sources.hn import HackerNewsAdapter
from app.sources.reddit import RedditAdapter
from app.sources.rss import RssAdapter
from app.sources.x import XAdapter
from app.sources.xiaohongshu import XiaohongshuAdapter
from app.sources.youtube import YoutubeAdapter
from tests.fakes.http import TableHttp
from tests.fakes.http import response
from tests.instrumentation import logs
from tests.unit.sources.conftest import FEED_URL
from tests.unit.sources.test_adapters_parse import BSKY_AUTHOR
from tests.unit.sources.test_adapters_parse import HN
from tests.unit.sources.test_adapters_parse import HN_FRONT
from tests.unit.sources.test_adapters_parse import NOTE_ID
from tests.unit.sources.test_adapters_parse import REDDIT_FEED
from tests.unit.sources.test_adapters_parse import YOUTUBE_FEED
from tests.unit.sources.test_adapters_parse import ScriptedBrowser
from tests.unit.sources.test_adapters_parse import fetch
from tests.unit.sources.test_adapters_parse import rendered
from tests.unit.sources.test_adapters_parse import served

_STORY = "4242"
_COMMENTS_URL = f"{HN}/items/{_STORY}"
_XHS_FEED = "https://www.xiaohongshu.com/explore?channel_id=homefeed.follow"
_NOTE_URL = f"https://www.xiaohongshu.com/explore/{NOTE_ID}?xsec_token=t"


def _hn_with_comments_reply(reply: HttpResponse | HttpError) -> TableHttp:
    http = served(
        HN_FRONT, {"hits": [{"objectID": _STORY, "title": "A new model", "points": 50}]}
    )

    http.serve(_COMMENTS_URL, reply)

    return http


class TestHackerNews:
    CONFIG = HackerNewsConfig(mode="front", min_points=0, comment_limit=3)

    @pytest.mark.parametrize(
        "reply", [HttpError.TIMEOUT, response(_COMMENTS_URL, "{}", status=500)]
    )
    def test_a_comment_request_that_failed_names_the_story(
        self, reply: HttpResponse | HttpError, caplog: pytest.LogCaptureFixture
    ) -> None:
        fetched = fetch(
            HackerNewsAdapter(), self.CONFIG, _hn_with_comments_reply(reply)
        )

        assert isinstance(fetched, list)
        assert [item.comments for item in fetched] == [()]

        assert logs.interface_record(caplog, "Failed to fetch HN comments.") == {
            "story": _STORY
        }

        assert logs.interface_records(caplog, "Unexpected HN item payload.") == []

    @pytest.mark.parametrize("body", ["not json", '{"children": "none"}'])
    def test_comments_in_an_unknown_shape_name_the_story(
        self, body: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        http = _hn_with_comments_reply(response(_COMMENTS_URL, body))

        fetched = fetch(HackerNewsAdapter(), self.CONFIG, http)

        assert isinstance(fetched, list)
        assert [item.comments for item in fetched] == [()]

        assert logs.interface_record(caplog, "Unexpected HN item payload.") == {
            "story": _STORY
        }

        assert logs.interface_records(caplog, "Failed to fetch HN comments.") == []

    def test_comments_that_arrive_log_neither_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        body = json.dumps({"children": [{"id": 2, "text": "top", "points": 9}]})
        http = _hn_with_comments_reply(response(_COMMENTS_URL, body))

        fetched = fetch(HackerNewsAdapter(), self.CONFIG, http)

        assert isinstance(fetched, list)
        assert [len(item.comments) for item in fetched] == [1]
        assert caplog.records == []


class TestX:
    def test_a_tweet_that_does_not_normalise_is_named_and_left_out(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """No timeline the adapter accepts makes a card fail here: the handle and
        the id are checked against the address pattern first, and a tweet without
        text gets a title from the handle. The item builder is replaced for one
        card so that the record is seen at all."""

        build = x._build_item

        monkeypatch.setattr(
            x,
            "_build_item",
            lambda source, card, *, now: (
                normalise.NormaliseError.INVALID_ITEM
                if card.id == "1790000000000000002"
                else build(source, card, now=now)
            ),
        )

        cards = [
            {"id": "1790000000000000001", "handle": "ada_l", "text": "kept"},
            {"id": "1790000000000000002", "handle": "ada_l", "text": "left out"},
        ]

        browser = ScriptedBrowser(
            {"https://x.com/home": rendered("https://x.com/home", cards)}
        )

        fetched = fetch(
            XAdapter(cookie="auth=1"),
            XConfig(mode="home"),
            TableHttp(),
            browser=browser,
        )

        assert isinstance(fetched, list)
        assert [item.title for item in fetched] == ["kept"]

        assert logs.interface_record(
            caplog, "Skipped a tweet that did not normalise."
        ) == {"tweet_id": "1790000000000000002", "error": "invalid_item"}


class TestXiaohongshu:
    CONFIG = XiaohongshuConfig(mode="following", comment_limit=2)

    def _fetch(
        self, note_page: RenderedPage | BrowserError, *, note_url: str = _NOTE_URL
    ) -> list[str]:
        """The titles of the items of a feed with one note, whose page is
        `note_page`."""

        card = {"note_id": NOTE_ID, "url": note_url, "title": "卡片标题"}

        browser = ScriptedBrowser(
            {_XHS_FEED: rendered(_XHS_FEED, [card]), note_url: note_page}
        )

        fetched = fetch(
            XiaohongshuAdapter(cookie="web_session=1"),
            self.CONFIG,
            TableHttp(),
            browser=browser,
        )

        assert isinstance(fetched, list)

        return [item.title for item in fetched]

    def test_a_note_page_that_did_not_load_names_the_note_and_the_error(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert self._fetch(BrowserError.TIMEOUT) == ["卡片标题"]

        assert logs.interface_record(
            caplog, "Note page failed to render; using feed card only."
        ) == {"note_id": NOTE_ID, "error": "timeout"}

    def test_a_note_page_of_another_shape_says_how_many_fields_were_wrong(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        extracted = {"comments": "wrong shape", "title": ["a list"], "desc": 7}

        assert self._fetch(rendered(_NOTE_URL, extracted)) == ["卡片标题"]

        assert logs.interface_record(
            caplog, "Note page extraction did not match the expected shape."
        ) == {"note_id": NOTE_ID, "issues": 3}

    def test_a_note_page_that_is_a_login_wall_names_the_note(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        wall = rendered(_NOTE_URL, {"likes": "9"}, html="<p>请完成验证</p>")

        assert self._fetch(wall) == ["卡片标题"]

        assert logs.interface_record(
            caplog, "Note page looks like a login wall; using feed card only."
        ) == {"note_id": NOTE_ID}

        assert caplog.messages == [
            "Note page looks like a login wall; using feed card only."
        ]

    def test_a_note_whose_address_is_no_web_link_is_named_and_left_out(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A card is accepted on its id alone, so its address can be anything."""

        address = "javascript:void(0)"

        assert self._fetch(rendered(address, {"title": "详情"}), note_url=address) == []

        assert logs.interface_record(
            caplog, "Skipped a note that did not normalise."
        ) == {"note_id": NOTE_ID, "error": "invalid_item"}

    def test_a_note_page_that_reads_well_logs_no_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert self._fetch(rendered(_NOTE_URL, {"title": "详情标题"})) == ["详情标题"]

        assert caplog.records == []


@pytest.mark.requirement("FR1.5")
@pytest.mark.parametrize(
    ("adapter", "config", "url", "status"),
    [
        (RssAdapter(), RssConfig(url=FEED_URL), FEED_URL, 410),
        (YoutubeAdapter(), YoutubeConfig(channel_id="UC123"), YOUTUBE_FEED, 404),
        (
            HackerNewsAdapter(),
            HackerNewsConfig(mode="front", min_points=0, comment_limit=0),
            HN_FRONT,
            503,
        ),
        (
            BlueskyAdapter(),
            BlueskyConfig(mode="author", handle="ada.example.com"),
            BSKY_AUTHOR,
            400,
        ),
        (
            RedditAdapter(),
            RedditConfig(subreddit="LocalLLaMA", sort="top", limit=15),
            REDDIT_FEED,
            403,
        ),
    ],
    ids=["rss", "youtube", "hn", "bluesky", "reddit"],
)
def test_a_source_that_answers_with_an_error_status_is_logged_with_the_status(
    adapter: ImplementsSourceAdapter,
    config: SourceConfig,
    url: str,
    status: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A status is the usual reason a source turns unhealthy: 404 or 410 when a feed
    moved, 403 when the site blocks the service, 5xx when it is down. Each asks
    something different of the operator."""

    fetched = fetch(adapter, config, served(url, "", status=status))

    assert fetched is FetchError.FETCH_FAILED

    assert logs.interface_record(caplog, "Source answered with an error status.") == {
        "url": url,
        "status": status,
    }
