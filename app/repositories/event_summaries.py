from abc import ABC
from abc import abstractmethod
from collections.abc import Sequence
from datetime import datetime
from typing import override

from pydantic import TypeAdapter

from app.adapters.database import ImplementsDatabase
from app.adapters.database import Row
from app.models import ItemKind
from app.models import Language
from app.models import Model
from app.models import Topic
from app.repositories._common import from_iso
from app.repositories._common import id_lists
from app.repositories._common import placeholders
from app.repositories._common import to_iso
from app.repositories._common import to_json

_ITEM_IDS = TypeAdapter(tuple[str, ...])
_ITEM_KINDS = TypeAdapter(dict[str, ItemKind])
_TOPICS = TypeAdapter(tuple[Topic, ...])


class SummaryTake(Model):
    quote: str
    language: Language
    author: str
    url: str
    stance: str


class SummaryPayload(Model):
    """What the entry shows besides the headline and the summary."""

    # Of the item the text was written from first, so the headline and the page behind
    # it stay together when the event gains items later.
    url: str | None
    takes: tuple[SummaryTake, ...] = ()


class StoredSummary(Model):
    """One text for one set of items of an event, the same for every reader."""

    event_id: str
    signature: str
    headline: str
    summary: str
    language: Language
    payload: SummaryPayload
    item_ids: tuple[str, ...]
    item_kinds: dict[str, ItemKind]
    topics: tuple[Topic, ...]
    title_key: str
    created_at: datetime


class ImplementsEventSummaryRepository(ABC):
    @abstractmethod
    async def save(self, summary: StoredSummary) -> None:
        """Keeps the text that is there: editions may have been made with it."""

    @abstractmethod
    async def list_for(
        self, event_ids: Sequence[str]
    ) -> dict[str, list[StoredSummary]]:
        """By event, newest first. An event without a summary is left out."""


class EventSummaryRepository(ImplementsEventSummaryRepository):
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    @override
    async def save(self, summary: StoredSummary) -> None:
        await self._db.execute(
            "INSERT INTO event_summaries (event_id, signature, headline, summary, "
            "language, payload_json, item_ids_json, item_kinds_json, topics_json, "
            "title_key, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (event_id, signature) DO NOTHING",
            (
                summary.event_id,
                summary.signature,
                summary.headline,
                summary.summary,
                summary.language,
                summary.payload.model_dump_json(),
                to_json(summary.item_ids),
                to_json(summary.item_kinds),
                to_json(summary.topics),
                summary.title_key,
                to_iso(summary.created_at),
            ),
        )

    @override
    async def list_for(
        self, event_ids: Sequence[str]
    ) -> dict[str, list[StoredSummary]]:
        found: dict[str, list[StoredSummary]] = {}

        for chunk in id_lists(event_ids):
            rows = await self._db.fetch_all(
                "SELECT * FROM event_summaries "  # nosec B608  # Question marks only.
                f"WHERE event_id IN ({placeholders(len(chunk))}) "
                "ORDER BY created_at DESC, signature",
                chunk,
            )

            for row in rows:
                found.setdefault(str(row["event_id"]), []).append(_to_summary(row))

        return found


def _to_summary(row: Row) -> StoredSummary:
    return StoredSummary(
        event_id=str(row["event_id"]),
        signature=str(row["signature"]),
        headline=str(row["headline"]),
        summary=str(row["summary"]),
        language=Language(str(row["language"])),
        payload=SummaryPayload.model_validate_json(str(row["payload_json"])),
        item_ids=_ITEM_IDS.validate_json(str(row["item_ids_json"])),
        item_kinds=_ITEM_KINDS.validate_json(str(row["item_kinds_json"])),
        topics=_TOPICS.validate_json(str(row["topics_json"])),
        title_key=str(row["title_key"]),
        created_at=from_iso(row["created_at"]),
    )
