"""Builders for the values the pipeline passes between its stages. Each one fills
every field with a plain default, so a test states only what it is about."""

import hashlib
from collections.abc import Sequence
from datetime import UTC
from datetime import datetime

from app.models import Comment
from app.models import DigestEventPlacement
from app.models import DigestSection
from app.models import Engagement
from app.models import EventWithItems
from app.models import ItemKind
from app.models import Language
from app.models import RankedEvent
from app.models import StoredItem
from app.models import Thread
from app.models import Topic

NOON = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


def item_id(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()


def stored_item(
    name: str,
    *,
    source_id: str = "alpha",
    kind: ItemKind = ItemKind.MEDIA,
    title: str | None = None,
    text: str = "Body text.",
    author: str | None = None,
    language: Language = Language.EN,
    published_at: datetime = NOON,
    engagement: Engagement | None = None,
    comments: Sequence[Comment] = (),
) -> StoredItem:
    url = f"https://{source_id}.example.org/{name}"

    return StoredItem(
        id=item_id(name),
        source_id=source_id,
        kind=kind,
        url=url,
        canonical_url=url,
        title=title or f"Title of {name}",
        author=author,
        language=language,
        published_at=published_at,
        text=text,
        engagement=engagement,
        comments=tuple(comments),
        first_seen_at=published_at,
        event_id=None,
    )


def thread(
    name: str,
    *,
    pinned: bool = False,
    day_count: int = 1,
    last_seen_at: datetime = NOON,
    title: str | None = None,
) -> Thread:
    return Thread(
        id=f"thr-{name}",
        title=title or f"Thread {name}",
        first_seen_at=last_seen_at,
        last_seen_at=last_seen_at,
        day_count=day_count,
        pinned=pinned,
        pinned_query=None,
    )


def event_with_items(
    name: str,
    items: Sequence[StoredItem],
    *,
    title: str | None = None,
    updated_at: datetime = NOON,
) -> EventWithItems:
    return EventWithItems(
        id=f"evt-{name}",
        thread_id=None,
        title=title or f"Event {name}",
        created_at=updated_at,
        updated_at=updated_at,
        centroid_item_id=items[0].id if items else None,
        items=tuple(items),
    )


def ranked_event(
    name: str,
    items: Sequence[StoredItem] | None = None,
    *,
    score: float = 0.5,
    topics: Sequence[Topic] = (Topic.MODELS,),
    in_thread: Thread | None = None,
) -> RankedEvent:
    members = [stored_item(f"{name}-item")] if items is None else list(items)

    return RankedEvent(
        id=f"evt-{name}",
        thread_id=None if in_thread is None else in_thread.id,
        title=f"Event {name}",
        created_at=NOON,
        updated_at=NOON,
        centroid_item_id=members[0].id if members else None,
        items=tuple(members),
        relevance_score=score,
        rationale="built for a test",
        thread=in_thread,
        topics=tuple(topics),
    )


def placement(
    event: RankedEvent,
    *,
    section: DigestSection = DigestSection.MODELS,
    position: int = 0,
    item_ids: Sequence[str] | None = None,
) -> DigestEventPlacement:
    return DigestEventPlacement(
        event=event,
        section=section,
        position=position,
        item_ids=tuple(item.id for item in event.items)
        if item_ids is None
        else tuple(item_ids),
    )
