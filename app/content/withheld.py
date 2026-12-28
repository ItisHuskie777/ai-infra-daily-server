from collections.abc import Sequence

from app.content.context import ContentContext
from app.models import DigestEventPlacement
from app.pipeline.link_policy import only_items_of_entry
from app.repositories.event_summaries import StoredSummary


async def usable_texts(
    ctx: ContentContext, placements: Sequence[DigestEventPlacement]
) -> dict[str, list[StoredSummary]]:
    """The stored texts of the events, without those written from an item that must not
    be shown any more: the text can still tell what the item said."""

    stored = await ctx.summaries.list_for([entry.event.id for entry in placements])

    held_back = await ctx.withdrawals.held_back(
        list(
            {id for texts in stored.values() for text in texts for id in text.item_ids}
        )
    )

    return {
        event_id: [text for text in texts if held_back.every.isdisjoint(text.item_ids)]
        for event_id, texts in stored.items()
    }


async def without_held_back(
    ctx: ContentContext,
    before: Sequence[DigestEventPlacement],
    traced: Sequence[DigestEventPlacement],
) -> list[DigestEventPlacement]:
    """Asked again after the originals: an original can be an item that was stored
    before, and an operator can have changed something since the run began."""

    events = await ctx.withdrawals.event_ids()

    held_back = await ctx.withdrawals.held_back(
        list({item.id for entry in traced for item in entry.event.items})
    )

    known = {entry.event.id: set(entry.item_ids) for entry in before}
    kept: list[DigestEventPlacement] = []

    for entry in traced:
        originals = set(entry.item_ids) - known[entry.event.id]

        # An article that was made from a withdrawn story tells the same story.
        if entry.event.id in events or not originals.isdisjoint(held_back.withdrawn):
            continue

        rest = only_items_of_entry(entry, lambda item: item.id not in held_back.every)

        if rest is not None:
            kept.append(rest)

    return kept
