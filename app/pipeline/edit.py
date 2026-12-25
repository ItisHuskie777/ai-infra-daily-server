from collections.abc import Sequence

from pydantic import BaseModel
from pydantic import Field

from app import logging
from app.context import StageContext
from app.models import DigestEventPlacement
from app.pipeline import _untrusted
from app.result import OnSuccess
from app.result import is_error

logger = logging.get_logger(__name__)

_SYSTEM_PROMPT = (
    "You are the editor of a daily AI-news email. You catch duplicate stories before "
    "the email goes out. " + _untrusted.RULE
)
_SAME_STORY_RULE = (
    '- "same_story": groups of candidate numbers that cover one story, for '
    "example the same announcement in English and in Chinese, or several "
    "reactions to one event. Group only when you are confident."
)


class _Groups(BaseModel):
    same_story: list[list[int]] = Field(default_factory=list)


def _describe(index: int, placement: DigestEventPlacement) -> str:
    items = sorted(
        placement.event.items, key=lambda item: item.published_at, reverse=True
    )

    headlines = " | ".join(_untrusted.fence(item.title) for item in items[:3])

    return f"[{index}] ({placement.section}) {headlines}"


def _candidate_lines(placements: Sequence[DigestEventPlacement]) -> list[str]:
    return [
        "Today's candidate stories, numbered, with up to three headlines each:",
        *(_describe(index, placement) for index, placement in enumerate(placements)),
        "",
    ]


def _merged(
    keep: DigestEventPlacement, others: Sequence[DigestEventPlacement]
) -> DigestEventPlacement:
    items = {item.id: item for item in keep.event.items}
    item_ids = list(keep.item_ids)

    for other in others:
        items.update({item.id: item for item in other.event.items})

        item_ids.extend(
            item_id for item_id in other.item_ids if item_id not in item_ids
        )

    return keep.model_copy(
        update={
            "event": keep.event.model_copy(update={"items": tuple(items.values())}),
            "item_ids": tuple(item_ids),
        }
    )


def apply_groups(
    placements: Sequence[DigestEventPlacement],
    same_story: Sequence[Sequence[str]],
) -> list[DigestEventPlacement]:
    """Pure: each group of event ids collapses into its highest-scoring member, which
    takes the others' items. Unknown or reused ids are ignored, so a sloppy reply cannot
    remove the wrong story."""

    places = {entry.event.id: index for index, entry in enumerate(placements)}
    merged: dict[int, DigestEventPlacement] = {}
    dropped: set[int] = set()

    for group in same_story:
        members = sorted(
            {places[event_id] for event_id in group if event_id in places} - dropped,
            key=lambda index: (-placements[index].event.relevance_score, index),
        )

        if len(members) < 2 or any(index in merged for index in members):
            continue

        keep, *rest = members
        merged[keep] = _merged(placements[keep], [placements[i] for i in rest])
        dropped.update(rest)

    return [
        merged.get(index, placement)
        for index, placement in enumerate(placements)
        if index not in dropped
    ]


async def find_same_story(
    ctx: StageContext, placements: Sequence[DigestEventPlacement]
) -> OnSuccess[tuple[tuple[str, ...], ...]]:
    """One model call over the whole pool: the groups of events that are one story
    reported several times. What a reader has received before is not known here."""

    found = await ctx.llm.complete_json(
        system=_SYSTEM_PROMPT,
        user="\n".join(
            [
                *_candidate_lines(placements),
                "Return JSON with one list:",
                _SAME_STORY_RULE,
            ]
        ),
        schema=_Groups,
        temperature=0.0,
    )

    if is_error(found):
        logger.warning(
            "Stories were not merged; the pool stays as it is.",
            extra={"error": str(found), "entries": len(placements)},
        )

        return found

    known = range(len(placements))

    return tuple(
        tuple(placements[index].event.id for index in group if index in known)
        for group in found.same_story
    )
