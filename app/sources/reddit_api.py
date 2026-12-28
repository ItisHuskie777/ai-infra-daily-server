import asyncio
import base64
from datetime import UTC
from datetime import datetime
from typing import override

import pydantic

from app import logging
from app.adapters.http import ImplementsFormPost
from app.context import FetchContext
from app.context import ImplementsSourceReader
from app.models import Engagement
from app.models import ItemKind
from app.models import RedditConfig
from app.models import Source
from app.models import SourceItem
from app.models import SourceKind
from app.result import OnSuccess
from app.result import is_error
from app.sources import identity
from app.sources import normalise
from app.sources._common import FetchError
from app.sources._common import answered

logger = logging.get_logger(__name__)

_TOKEN_URL = "https://www.reddit.com/api/v1/access_token"  # nosec B105  # An address.
_API_BASE = "https://oauth.reddit.com"
_SITE = "https://www.reddit.com"
_TOO_MANY_REQUESTS = 429


class _Token(pydantic.BaseModel):
    access_token: str = pydantic.Field(min_length=1)


class _Post(pydantic.BaseModel):
    title: str
    permalink: str = pydantic.Field(pattern=r"^/")
    created_utc: float = pydantic.Field(ge=0, lt=4_102_444_800)
    url: str | None = None
    author: str | None = None
    selftext: str = ""
    is_self: bool = False
    stickied: bool = False
    score: int = 0
    num_comments: int = 0


class _Child(pydantic.BaseModel):
    data: _Post


class _Children(pydantic.BaseModel):
    children: list[_Child]


class _Listing(pydantic.BaseModel):
    data: _Children


def _to_item(post: _Post, source: Source) -> OnSuccess[SourceItem]:
    return normalise.build_item(
        source_id=source.id,
        origin=identity.origin_of(source),
        kind=ItemKind.DISCUSSION,
        # NOTE: The reader is sent to the thread, whatever page the post links to.
        url=f"{_SITE}{post.permalink}",
        canonical_source=None if post.is_self else post.url,
        title=normalise.strip_html(post.title),
        author=post.author,
        text=normalise.strip_html(post.selftext),
        published_at=datetime.fromtimestamp(post.created_utc, tz=UTC),
        language_hint=source.language,
        engagement=Engagement(score=post.score, comments=post.num_comments),
    )


def _parsed(body: bytes, source: Source) -> OnSuccess[list[SourceItem]]:
    try:
        listing = _Listing.model_validate_json(body)
    except pydantic.ValidationError:
        return FetchError.PARSE_FAILED

    items: list[SourceItem] = []

    for child in listing.data.children:
        if child.data.stickied:
            continue

        item = _to_item(child.data, source)

        if is_error(item):
            logger.debug(
                "Skipped an invalid Reddit API post.",
                extra={"source": source.id, "error": str(item)},
            )

            continue

        items.append(item)

    return items


class RedditApiAdapter(ImplementsSourceReader):
    """Reads a subreddit through Reddit's API as a registered application. Reddit's
    terms want that of a service; without credentials nothing is asked of it."""

    __slots__ = ("_client_id", "_client_secret", "_forms", "_lock", "_token")

    def __init__(
        self, forms: ImplementsFormPost, *, client_id: str, client_secret: str
    ) -> None:
        self._forms = forms
        self._client_id = client_id
        self._client_secret = client_secret
        self._lock = asyncio.Lock()
        # Lives for a day at Reddit and here for one run.
        self._token: str | None = None

    @property
    @override
    def kind(self) -> SourceKind:
        return "reddit"

    @override
    async def fetch(
        self, ctx: FetchContext, source: Source
    ) -> OnSuccess[list[SourceItem]]:
        if not isinstance(source.config, RedditConfig):
            return FetchError.UNSUPPORTED

        if "" in {self._client_id, self._client_secret}:
            return FetchError.NOT_CONFIGURED

        token = await self._signed_in()

        if is_error(token):
            return token

        config = source.config

        response = await ctx.http.get(
            f"{_API_BASE}/r/{config.subreddit}/{config.sort}"
            f"?t=day&limit={config.limit}&raw_json=1",
            headers={"authorization": f"Bearer {token}"},
        )

        if not is_error(response) and response.status == _TOO_MANY_REQUESTS:
            return FetchError.RATE_LIMITED

        if not answered(response):
            return FetchError.FETCH_FAILED

        return _parsed(response.body, source)

    async def _signed_in(self) -> OnSuccess[str]:
        async with self._lock:
            if self._token is not None:
                return self._token

            credentials = f"{self._client_id}:{self._client_secret}".encode()

            response = await self._forms.post_form(
                _TOKEN_URL,
                {"grant_type": "client_credentials"},
                headers={
                    "authorization": f"Basic {base64.b64encode(credentials).decode()}"
                },
            )

            if not answered(response):
                return FetchError.FETCH_FAILED

            try:
                self._token = _Token.model_validate_json(response.body).access_token
            except pydantic.ValidationError:
                return FetchError.PARSE_FAILED

            return self._token
