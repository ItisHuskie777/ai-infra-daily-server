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


def allowed_items[E: EventWithItems](event: E) -> E | None:
    """The event without the items at a blocked address; None when none is left."""

    items = tuple(item for item in event.items if _is_allowed(item))

    return event.model_copy(update={"items": items}) if items else None


def allowed_entry(placement: DigestEventPlacement) -> DigestEventPlacement | None:
    event = allowed_items(placement.event)

    if event is None:
        return None

    kept = {item.id for item in event.items}

    return placement.model_copy(
        update={
            "event": event,
            "item_ids": tuple(id_ for id_ in placement.item_ids if id_ in kept),
        }
    )
