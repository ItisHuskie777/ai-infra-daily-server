from collections.abc import Mapping
from collections.abc import Sequence

from app.models import EventWithItems
from app.models import ItemKind
from app.models import Source
from app.models import StoredItem
from app.pipeline import _items
from app.sources import identity


def _authority(item: StoredItem, sources: Mapping[str, Source]) -> int | None:
    """How well the item can speak for its address, 0 being best, or None when it is
    only what somebody else says is there."""

    source = sources.get(item.source_id)

    if source is None:
        return None

    if identity.is_at_own_site(source, item.canonical_url):
        return 0

    # NOTE: An original that was traced belongs to the source that led to it, and was
    # read at its address by the service itself.
    if (
        item.kind is ItemKind.PRIMARY
        and identity.kind_of(source) is not ItemKind.PRIMARY
    ):
        return 1

    return None


def speaker_of(
    items: Sequence[StoredItem], sources: Mapping[str, Source]
) -> StoredItem | None:
    """Of items with one address, the one that has the word of the publisher."""

    ranked = [
        ((authority, item.first_seen_at, item.id), item)
        for item in items
        if (authority := _authority(item, sources)) is not None
    ]

    return min(ranked, key=lambda entry: entry[0])[1] if len(ranked) > 0 else None


def is_borrowed(item: StoredItem, sources: Mapping[str, Source]) -> bool:
    """Whether the item leads to the site of another source, which has not said itself
    what is there."""

    return _authority(item, sources) is None and any(
        source.enabled and identity.is_at_own_site(source, item.url)
        for source in sources.values()
        if source.id != item.source_id
    )


def by_address(items: Sequence[StoredItem]) -> dict[str, list[StoredItem]]:
    found: dict[str, list[StoredItem]] = {}

    for item in items:
        found.setdefault(item.canonical_url, []).append(item)

    return found


def _beside(item: StoredItem, speaker: StoredItem) -> StoredItem | None:
    """What an item adds to the one that speaks for its address: a discussion its score
    and its comments, and any other nothing."""

    if item is speaker:
        return item

    if item.kind is not ItemKind.DISCUSSION:
        return None

    return item.model_copy(
        update={"title": speaker.title, "language": speaker.language, "text": ""}
    )


def as_published[E: EventWithItems](event: E, sources: Mapping[str, Source]) -> E:
    """The event with the publisher's own words wherever there are any: whoever else
    names the address changes neither the title nor the text."""

    speakers = {
        address: speaker
        for address, group in by_address(event.items).items()
        if len(group) > 1 and (speaker := speaker_of(group, sources)) is not None
    }

    if len(speakers) == 0:
        return event

    items = tuple(
        kept
        for item in event.items
        if (kept := _beside(item, speakers.get(item.canonical_url, item))) is not None
    )

    titles = {item.title: item for item in event.items}
    named_by = titles.get(event.title)

    title = (
        event.title
        if named_by is None or named_by.canonical_url not in speakers
        else speakers[named_by.canonical_url].title
    )

    return event.model_copy(update={"items": items, "title": title})


def coverage(items: Sequence[StoredItem]) -> frozenset[str]:
    """The sources that carry the story. One address counts once, however many name
    it."""

    first = {
        address: min(
            group,
            key=lambda item: (_items.KIND_ORDER[item.kind], item.published_at, item.id),
        )
        for address, group in by_address(items).items()
    }

    return frozenset(item.source_id for item in first.values())
