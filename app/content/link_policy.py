from collections.abc import Callable

from app import settings
from app.models import DigestEventPlacement
from app.models import EventWithItems
from app.models import StoredItem
from app.pipeline import render


def is_blocked(url: str) -> bool:
    """Whether the operator keeps readers away from this address. A blocked domain
    includes its subdomains."""

    link = render.web_link(url)

    if link is None:
        return False

    host = link.domain.partition(":")[0]

    return any(
        host == domain or host.endswith(f".{domain}")
        for domain in settings.LINK_DOMAIN_BLOCKLIST
    )


def _is_allowed(item: StoredItem) -> bool:
    return not is_blocked(item.url) and not is_blocked(item.canonical_url)


def only_items[E: EventWithItems](
    event: E, is_kept: Callable[[StoredItem], bool]
) -> E | None:
    """The event without the other items; None when none is left. Its title is that of
    an item, so it goes with that item."""

    items = tuple(item for item in event.items if is_kept(item))

    if len(items) == 0:
        return None

    left_out = {item.title for item in event.items} - {item.title for item in items}
    title = items[0].title if event.title in left_out else event.title

    return event.model_copy(update={"items": items, "title": title})


def only_items_of_entry(
    placement: DigestEventPlacement, is_kept: Callable[[StoredItem], bool]
) -> DigestEventPlacement | None:
    """None when none of the items it shows is left."""

    event = only_items(placement.event, is_kept)

    if event is None:
        return None

    kept = {item.id for item in event.items}
    item_ids = tuple(id_ for id_ in placement.item_ids if id_ in kept)

    if len(item_ids) == 0:
        return None

    return placement.model_copy(update={"event": event, "item_ids": item_ids})


def allowed_items[E: EventWithItems](event: E) -> E | None:
    """The event without the items at a blocked address."""

    return only_items(event, _is_allowed)


def allowed_entry(placement: DigestEventPlacement) -> DigestEventPlacement | None:
    return only_items_of_entry(placement, _is_allowed)
