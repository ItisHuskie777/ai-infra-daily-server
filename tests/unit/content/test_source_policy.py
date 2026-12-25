import json

import pytest

from app import settings
from app.content import source_policy
from app.content.source_policy import CookieSourceAdapter
from app.models import Language
from app.models import RedditConfig
from app.models import Source
from app.models import SourceCategory
from app.models import SourceConfig
from app.models import XConfig
from app.models import XiaohongshuConfig
from app.result import is_error
from app.sources import registry
from app.sources._common import FetchError
from app.sources.reddit_api import RedditApiAdapter
from tests.fakes.adapters import ScriptedAdapter
from tests.fakes.http import TableHttp
from tests.fakes.http import response
from tests.fakes.world import World

_TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
_LISTING_URL = "https://oauth.reddit.com/r/LocalLLaMA/top?t=day&limit=25&raw_json=1"
_SUBREDDIT = RedditConfig(subreddit="LocalLLaMA", sort="top", limit=25)


def _source(config: SourceConfig) -> Source:
    return Source(
        id="s1",
        name="S1",
        category=SourceCategory.COMMUNITY,
        language=Language.EN,
        enabled=True,
        weight=1.0,
        config=config,
    )


class TestCookies:
    @pytest.mark.parametrize(
        ("kind", "config"),
        [
            ("x", XConfig(mode="home")),
            ("xiaohongshu", XiaohongshuConfig(mode="following", comment_limit=0)),
        ],
    )
    async def test_the_timeline_of_a_person_is_refused_even_with_an_approval(
        self, world: World, kind: str, config: SourceConfig
    ) -> None:
        inner = ScriptedAdapter()

        fetched = await CookieSourceAdapter(inner).fetch(world.ctx, _source(config))

        assert settings.COOKIE_SOURCES_APPROVED != ""
        assert fetched is FetchError.NOT_ALLOWED
        assert inner.fetched == []
        adapters = source_policy.create_adapters(TableHttp())
        assert isinstance(adapters[kind], CookieSourceAdapter)

    async def test_a_public_page_needs_an_approval(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inner = ScriptedAdapter()
        guarded = CookieSourceAdapter(inner)
        source = _source(XConfig(mode="user", handle="someone"))

        assert await guarded.fetch(world.ctx, source) == []

        monkeypatch.setattr(settings, "COOKIE_SOURCES_APPROVED", "")

        assert await guarded.fetch(world.ctx, source) is FetchError.NOT_CONFIGURED
        assert inner.fetched == ["s1"]
        assert not source_policy.cookies_in_use()

    def test_no_default_source_reads_a_timeline_and_reddit_waits_for_credentials(
        self,
    ) -> None:
        sources = source_policy.default_sources()

        assert not any(map(source_policy._reads_a_private_timeline, sources))
        assert [s.enabled for s in sources if isinstance(s.config, RedditConfig)]
        assert not any(s.enabled for s in sources if isinstance(s.config, RedditConfig))

        assert set(source_policy.create_adapters(TableHttp())) == {
            *registry.ADAPTERS,
            "reddit",
        }


class TestReddit:
    @staticmethod
    def _listing(*posts: dict[str, object]) -> str:
        return json.dumps({"data": {"children": [{"data": post} for post in posts]}})

    async def test_without_credentials_nothing_is_asked(self, world: World) -> None:
        adapter = RedditApiAdapter(world.http, client_id="", client_secret="")

        fetched = await adapter.fetch(world.ctx, _source(_SUBREDDIT))

        assert fetched is FetchError.NOT_CONFIGURED
        assert world.http.gets == []
        assert world.http.posts == []

    async def test_posts_are_read_as_the_registered_application(
        self, world: World
    ) -> None:
        world.http.serve(_TOKEN_URL, json.dumps({"access_token": "t0k"}))

        world.http.serve(
            _LISTING_URL,
            self._listing(
                {
                    "title": "A new model",
                    "permalink": "/r/LocalLLaMA/comments/1/a_new_model/",
                    "created_utc": 1_793_000_000,
                    "url": "https://news.example.org/model",
                    "score": 12,
                    "num_comments": 3,
                },
                {
                    "title": "Rules",
                    "permalink": "/r/LocalLLaMA/comments/2/rules/",
                    "created_utc": 1_793_000_000,
                    "stickied": True,
                },
            ),
        )

        adapter = RedditApiAdapter(world.http, client_id="id", client_secret="secret")
        source = _source(_SUBREDDIT)

        items = await adapter.fetch(world.ctx, source)
        await adapter.fetch(world.ctx, source)

        assert not is_error(items)
        assert [item.title for item in items] == ["A new model"]

        assert items[0].url == (
            "https://www.reddit.com/r/LocalLLaMA/comments/1/a_new_model/"
        )

        assert items[0].canonical_url == "https://news.example.org/model"
        assert [post[0] for post in world.http.posts] == [_TOKEN_URL]
        assert world.http.posts[0][2] == {"authorization": "Basic aWQ6c2VjcmV0"}

    @pytest.mark.parametrize(
        ("status", "body", "expected"),
        [
            (429, "", FetchError.RATE_LIMITED),
            (500, "", FetchError.FETCH_FAILED),
            (200, "<html>", FetchError.PARSE_FAILED),
        ],
    )
    async def test_an_answer_without_posts_is_an_error(
        self, world: World, status: int, body: str, expected: FetchError
    ) -> None:
        world.http.serve(_TOKEN_URL, json.dumps({"access_token": "t0k"}))
        world.http.serve(_LISTING_URL, response(_LISTING_URL, body, status=status))
        adapter = RedditApiAdapter(world.http, client_id="id", client_secret="secret")
        source = _source(_SUBREDDIT)

        assert await adapter.fetch(world.ctx, source) is expected
