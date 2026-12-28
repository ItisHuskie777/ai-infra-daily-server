from collections.abc import Mapping
from typing import get_args
from typing import override

from app import settings
from app.context import ImplementsSourceAdapter
from app.context import StageContext
from app.models import RedditConfig
from app.models import Source
from app.models import SourceItem
from app.models import SourceKind
from app.models import XConfig
from app.models import XiaohongshuConfig
from app.result import OnSuccess
from app.sources import seeds
from app.sources._common import FetchError
from app.sources.isolated import IsolatedAdapter
from app.sources.worker import BROWSER_KINDS


def _reads_a_private_timeline(source: Source) -> bool:
    """The page that a person's account shows to that person."""

    match source.config:
        case XConfig(mode="home") | XiaohongshuConfig(mode="following"):
            return True
        case _:
            return False


class CookieSourceAdapter(ImplementsSourceAdapter):
    """A source read with the session of a person: public pages only, and only under an
    approval that the operator has named."""

    __slots__ = ("_inner",)

    def __init__(self, inner: ImplementsSourceAdapter) -> None:
        self._inner = inner

    @property
    @override
    def kind(self) -> SourceKind:
        return self._inner.kind

    @override
    async def fetch(
        self, ctx: StageContext, source: Source
    ) -> OnSuccess[list[SourceItem]]:
        if _reads_a_private_timeline(source):
            return FetchError.NOT_ALLOWED

        if settings.COOKIE_SOURCES_APPROVED == "":
            return FetchError.NOT_CONFIGURED

        return await self._inner.fetch(ctx, source)


def cookies_in_use() -> bool:
    has_cookie = settings.XIAOHONGSHU_COOKIE != "" or settings.X_COOKIE != ""

    return has_cookie and settings.COOKIE_SOURCES_APPROVED != ""


def _credentials_for(kind: SourceKind) -> dict[str, str]:
    """The settings with which the process of a source signs in at that source."""

    match kind:
        case "reddit":
            return {
                "REDDIT_CLIENT_ID": settings.REDDIT_CLIENT_ID,
                "REDDIT_CLIENT_SECRET": settings.REDDIT_CLIENT_SECRET,
            }
        case "x":
            return {"X_COOKIE": settings.X_COOKIE}
        case "xiaohongshu":
            return {"XIAOHONGSHU_COOKIE": settings.XIAOHONGSHU_COOKIE}
        case _:
            return {}


def _create_adapter(kind: SourceKind) -> ImplementsSourceAdapter:
    isolated = IsolatedAdapter(kind, credentials=_credentials_for(kind))

    return CookieSourceAdapter(isolated) if kind in BROWSER_KINDS else isolated


def create_adapters() -> Mapping[str, ImplementsSourceAdapter]:
    return {kind: _create_adapter(kind) for kind in get_args(SourceKind.__value__)}


def default_sources() -> list[Source]:
    """Reddit starts disabled: it needs credentials, and an operator who has them
    enables it."""

    return [
        source.model_copy(update={"enabled": False})
        if isinstance(source.config, RedditConfig)
        else source
        for source in seeds.DEFAULT_SOURCES
    ]
