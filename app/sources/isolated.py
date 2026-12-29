from collections.abc import Mapping
from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from typing import override

import pydantic
from pydantic import Field

from app import logging
from app import settings
from app.adapters import child
from app.adapters.child import ChildError
from app.context import ImplementsSourceAdapter
from app.context import StageContext
from app.models import Comment
from app.models import Model
from app.models import Source
from app.models import SourceItem
from app.models import SourceKind
from app.result import OnSuccess
from app.result import is_error
from app.sources import identity
from app.sources import normalise
from app.sources._common import FetchError
from app.sources.worker import Request

logger = logging.get_logger(__name__)

_WORKER = child.python_module("app.sources.worker")


def _breach(error: ChildError) -> FetchError:
    match error:
        case ChildError.OUT_OF_MEMORY:
            return FetchError.OUT_OF_MEMORY
        case ChildError.OUT_OF_PROCESSOR_TIME:
            return FetchError.OUT_OF_PROCESSOR_TIME
        case ChildError.TOO_MUCH_OUTPUT:
            return FetchError.TOO_MUCH_OUTPUT
        case _:
            return FetchError.CRASHED


def _admitted(source: Source, claimed: SourceItem) -> OnSuccess[SourceItem]:
    """The item built again from its plain fields. Who said it, what kind of item it is
    and its id follow from the source here, whatever the process claims."""

    return normalise.build_item(
        source_id=source.id,
        origin=identity.origin_of(source),
        kind=identity.kind_of(source),
        url=claimed.url,
        canonical_source=claimed.canonical_url,
        title=claimed.title,
        author=claimed.author,
        text=claimed.text,
        published_at=claimed.published_at,
        language_hint=claimed.language,
        engagement=claimed.engagement,
        comments=claimed.comments,
        tags=claimed.tags,
    )


class _ClaimedItem(SourceItem):
    """Bounded while it is read, since a few megabytes of small lists become hundreds
    of megabytes of objects."""

    comments: tuple[Comment, ...] = Field(default=(), max_length=normalise.MAX_COMMENTS)
    tags: tuple[str, ...] = Field(default=(), max_length=normalise.MAX_TAGS)


class _Claims(Model):
    """An `Answer` from a process that may not be the worker any more."""

    items: tuple[_ClaimedItem, ...] = Field(
        default=(), max_length=settings.MAX_ITEMS_PER_SOURCE
    )
    error: FetchError | None = None


def _is_a_moment(claimed: datetime) -> bool:
    """False for a time without a zone and for one that UTC has no day for. Neither can
    be compared or stored, and the worker writes neither."""

    if claimed.tzinfo is None:
        return False

    try:
        claimed.astimezone(UTC)
    except OverflowError:
        return False

    return True


class IsolatedAdapter(ImplementsSourceAdapter):
    """Has each source read by a process that lives for this one fetch
    (`app/sources/worker.py`). What a source sends is written by strangers and goes
    through parsers, so it is kept away from the credentials and the memory of the
    content run."""

    __slots__ = ("_command", "_credentials", "_kind")

    def __init__(
        self,
        kind: SourceKind,
        *,
        credentials: Mapping[str, str],
        command: Sequence[str] = _WORKER,
    ) -> None:
        """`credentials` are settings, and only those of the site itself."""

        self._kind: SourceKind = kind
        self._credentials = credentials
        self._command = command

    @property
    @override
    def kind(self) -> SourceKind:
        return self._kind

    @override
    async def fetch(
        self, ctx: StageContext, source: Source
    ) -> OnSuccess[list[SourceItem]]:
        request = Request(
            source=source,
            known=frozenset(
                await ctx.items.list_addresses(
                    source.id, limit=settings.SOURCE_KNOWN_ADDRESSES
                )
            ),
            log_scope={
                name: str(value) for name, value in logging.current_scope().items()
            },
        )

        output = await child.run(
            self._command,
            request=request.model_dump_json().encode(),
            environment={**settings.SOURCE_PROCESS_ENVIRONMENT, **self._credentials},
            max_output_bytes=settings.SOURCE_PROCESS_OUTPUT_BYTES,
        )

        if isinstance(output, ChildError):
            return _breach(output)

        if is_error(output):
            return FetchError.CRASHED

        try:
            answer = _Claims.model_validate_json(output)
        except pydantic.ValidationError:
            return FetchError.CRASHED

        if answer.error is not None:
            return answer.error

        if not all(_is_a_moment(claimed.published_at) for claimed in answer.items):
            return FetchError.CRASHED

        admitted = (_admitted(source, claimed) for claimed in answer.items)

        return [item for item in admitted if not is_error(item)]
