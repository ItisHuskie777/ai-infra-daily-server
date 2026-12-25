import asyncio
from collections.abc import Sequence
from datetime import datetime
from typing import override

from app.context import AbstractContext
from app.context import ImplementsSourceAdapter
from app.models import ItemKind
from app.models import Language
from app.models import Source
from app.models import SourceItem
from app.models import SourceKind
from app.result import OnSuccess
from app.result import is_error
from app.sources import normalise
from app.sources._common import FetchError

type Behaviour = list[SourceItem] | FetchError | Exception | float

_BODY = "This paragraph stands in for the body of a report. " * 6


def make_item(
    source_id: str,
    slug: str,
    *,
    published_at: datetime,
    story: str | None = None,
    title: str | None = None,
    text: str | None = None,
    kind: ItemKind = ItemKind.MEDIA,
    author: str | None = None,
    language_hint: Language | None = None,
) -> SourceItem:
    """A valid item at `https://<source>.example.org/<slug>`. Items that share `story`
    get near-identical vectors from `HashEmbeddings`, so they form one event."""

    marker = "" if story is None else f"[story:{story}] "

    built = normalise.build_item(
        source_id=source_id,
        kind=kind,
        url=f"https://{source_id}.example.org/{slug}",
        title=title or f"Report {slug} from {source_id}",
        text=f"{marker}{_BODY}" if text is None else text,
        published_at=published_at,
        author=author,
        language_hint=language_hint,
    )

    assert not is_error(built)

    return built


class ScriptedAdapter(ImplementsSourceAdapter):
    """One behaviour per source id: return items, return an error value, raise, or
    sleep for some seconds and then return nothing. A source with no behaviour returns
    an empty list. `fetched` records the source ids asked for, in order."""

    __slots__ = ("_behaviours", "_kind", "fetched")

    def __init__(self, kind: SourceKind = "rss") -> None:
        self._kind: SourceKind = kind
        self._behaviours: dict[str, Behaviour] = {}
        self.fetched: list[str] = []

    @property
    @override
    def kind(self) -> SourceKind:
        return self._kind

    def give(self, source_id: str, items: Sequence[SourceItem]) -> None:
        self._behaviours[source_id] = list(items)

    def add(self, source_id: str, items: Sequence[SourceItem]) -> None:
        """The new items go first, as a feed lists its newest entries first. The
        service keeps the newest entries of a source and breaks a tie of publication
        times by the order of the feed."""

        current = self._behaviours.get(source_id)
        kept = current if isinstance(current, list) else []
        self._behaviours[source_id] = [*items, *kept]

    def fail(self, source_id: str, error: FetchError = FetchError.FETCH_FAILED) -> None:
        self._behaviours[source_id] = error

    def explode(self, source_id: str, error: Exception | None = None) -> None:
        self._behaviours[source_id] = error or RuntimeError("scripted adapter failure")

    def hang(self, source_id: str, seconds: float) -> None:
        self._behaviours[source_id] = seconds

    def clear(self, source_id: str) -> None:
        self._behaviours.pop(source_id, None)

    @override
    async def fetch(
        self, ctx: AbstractContext, source: Source
    ) -> OnSuccess[list[SourceItem]]:
        self.fetched.append(source.id)
        behaviour = self._behaviours.get(source.id, [])

        if isinstance(behaviour, Exception):
            raise behaviour

        if isinstance(behaviour, float):
            await asyncio.sleep(behaviour)  # smell: the fake of a source that hangs

            return []

        if isinstance(behaviour, FetchError):
            return behaviour

        return list(behaviour)
