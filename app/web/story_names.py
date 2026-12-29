import time
from typing import NamedTuple

from app.web.context import WebContext

_KEPT_SECONDS = 60.0
# Several times the stories of the editions whose links are still opened.
_MAX_KEPT = 4_000


class StoryName(NamedTuple):
    headline: str
    language: str


class _Kept(NamedTuple):
    # None for a story that is no more.
    name: StoryName | None
    until: float


class StoryNames:
    """The headlines that the pages of the links in an email show, each kept for a
    minute. A mail scanner opens every link of every email, and the emails of a day are
    about the same few hundred stories.

    Only for what a page says: what an answer does is read from the database."""

    __slots__ = ("_ctx", "_kept")

    def __init__(self, ctx: WebContext) -> None:
        self._ctx = ctx
        self._kept: dict[str, _Kept] = {}

    async def find(self, event_id: str) -> StoryName | None:
        now = time.monotonic()
        kept = self._kept.get(event_id)

        if kept is not None and now < kept.until:
            return kept.name

        story = await self._ctx.reactions.event_taste(event_id)
        name = None if story is None else StoryName(story.headline, story.language)
        # Behind the others again, so that the first is always the oldest.
        self._kept.pop(event_id, None)

        if len(self._kept) >= _MAX_KEPT:
            del self._kept[next(iter(self._kept))]

        self._kept[event_id] = _Kept(name=name, until=now + _KEPT_SECONDS)

        return name
