import hashlib
from collections.abc import Sequence

from app import logging
from app import settings
from app.content import summaries
from app.content.context import ContentContext
from app.models import DigestEventPlacement
from app.pipeline import edit
from app.pipeline import rank
from app.pipeline import same_story
from app.repositories.pool_reviews import PoolReview
from app.result import is_error

logger = logging.get_logger(__name__)


def _fingerprint(placements: Sequence[DigestEventPlacement]) -> str:
    entries = sorted(
        f"{entry.event.id} {summaries.signature_of(entry.item_ids)}"
        for entry in placements
    )

    return hashlib.sha256(
        "\n".join([settings.LLM_MODEL, *entries]).encode()
    ).hexdigest()


async def _merged(
    ctx: ContentContext,
    placements: Sequence[DigestEventPlacement],
    groups: Sequence[Sequence[str]],
) -> list[DigestEventPlacement]:
    """A stored answer passes the same check as a new one, so that a changed check
    counts at once."""

    if len(groups) == 0:
        return list(placements)

    vectors = await rank.centroid_vectors(ctx, [entry.event for entry in placements])

    return edit.apply_groups(placements, same_story.plausible_groups(groups, vectors))


async def merge_same_story(
    ctx: ContentContext, placements: Sequence[DigestEventPlacement]
) -> list[DigestEventPlacement]:
    """The question holds the whole pool, some 45,000 tokens at 600 entries, and most
    hours bring nothing new. So it is asked only when the entries or their items have
    changed since the last answer. A failed review is not kept: the next run asks."""

    if len(placements) < 2:
        return list(placements)

    fingerprint = _fingerprint(placements)
    latest = await ctx.reviews.latest()

    if latest is not None and latest.fingerprint == fingerprint:
        logger.info(
            "The pool is unchanged; its last review was used again.",
            extra={"entries": len(placements)},
        )

        return await _merged(ctx, placements, latest.same_story)

    found = await edit.find_same_story(ctx, placements)

    if is_error(found):
        return list(placements)

    await ctx.reviews.replace(PoolReview(fingerprint=fingerprint, same_story=found))

    return await _merged(ctx, placements, found)
