import math
from collections.abc import Sequence

from app import settings
from app.models import DigestEventPlacement
from app.models import DigestSection
from app.models import ItemKind
from app.models import Model
from app.models import RankedEvent
from app.models import StoredItem
from app.models import Topic
from app.pipeline import _items

_VOICE_KINDS = frozenset({ItemKind.COMMENTARY})
_SECTION_OF_TOPIC: dict[Topic, DigestSection] = {
    Topic.MODELS: DigestSection.MODELS,
    Topic.OPEN_SOURCE: DigestSection.MODELS,
    Topic.RESEARCH: DigestSection.RESEARCH,
    Topic.TRAINING: DigestSection.MODELS,
    Topic.INFERENCE: DigestSection.INFRASTRUCTURE,
    Topic.HARDWARE: DigestSection.INFRASTRUCTURE,
    Topic.AGENTS: DigestSection.AGENTS,
    Topic.TOOLING: DigestSection.AGENTS,
    Topic.BUSINESS: DigestSection.BUSINESS,
    Topic.PRODUCTS: DigestSection.BUSINESS,
    Topic.POLICY: DigestSection.POLICY,
}


class _Candidate(Model):
    rank: int
    event: RankedEvent
    items: tuple[StoredItem, ...]
    section: DigestSection
    has_voice: bool


def _item_order(item: StoredItem) -> tuple[int, int, float]:
    return (
        _items.KIND_ORDER[item.kind],
        -_items.engagement_value(item),
        item.published_at.timestamp(),
    )


def section_for(topics: Sequence[Topic]) -> DigestSection:
    """The category of an event is that of its main (first) topic."""

    if len(topics) == 0:
        return DigestSection.OTHER

    return _SECTION_OF_TOPIC[topics[0]]


def title_key(title: str) -> str:
    """Letters and digits only, lower case: the same headline published again under a
    new address has the same key."""

    return "".join(character for character in title.lower() if character.isalnum())


def _by_section(
    candidates: Sequence[_Candidate],
) -> dict[DigestSection, list[_Candidate]]:
    queues: dict[DigestSection, list[_Candidate]] = {}

    for candidate in candidates:
        queues.setdefault(candidate.section, []).append(candidate)

    return queues


def _to_candidate(event: RankedEvent, rank: int) -> _Candidate:
    items = sorted(event.items, key=_item_order)

    return _Candidate(
        rank=rank,
        event=event,
        items=tuple(items),
        section=section_for(event.topics),
        has_voice=any(item.kind in _VOICE_KINDS for item in items),
    )


def _pick_with_voice_share(
    candidates: Sequence[_Candidate], *, limit: int
) -> list[_Candidate]:
    """The first `limit` candidates in the order given, with voice events swapped in
    from below the cut until their share is met (FR5.2); the result keeps the order
    given."""

    selected = list(candidates[:limit])
    reserve = [candidate for candidate in candidates[limit:] if candidate.has_voice]
    minimum_voice = math.ceil(limit * settings.INDIVIDUAL_VOICE_MIN_SHARE)
    voice_count = sum(1 for candidate in selected if candidate.has_voice)

    while voice_count < minimum_voice and len(reserve) > 0:
        replaceable = [
            index for index, candidate in enumerate(selected) if not candidate.has_voice
        ]

        if len(replaceable) == 0:
            break

        selected[replaceable[-1]] = reserve.pop(0)
        voice_count += 1

    return sorted(selected, key=lambda candidate: candidate.rank)


def best_of_sections(
    events: Sequence[RankedEvent], *, limit: int
) -> dict[DigestSection, list[DigestEventPlacement]]:
    """The best `limit` events of each category, best first, with the share of
    individual voices. This is a stock that digests are cut from, so the rules on
    variety, which are about one reader's page, are not applied here."""

    candidates = [_to_candidate(event, rank) for rank, event in enumerate(events)]

    return {
        section: [
            _to_placement(candidate)
            for candidate in _pick_with_voice_share(queue, limit=limit)
        ]
        for section, queue in _by_section(candidates).items()
    }


def reordered(placement: DigestEventPlacement) -> DigestEventPlacement:
    """The items in the order an entry shows them: the one it links to first."""

    items = sorted(_items.chosen_items(placement), key=_item_order)

    return placement.model_copy(update={"item_ids": tuple(item.id for item in items)})


def _to_placement(candidate: _Candidate) -> DigestEventPlacement:
    return DigestEventPlacement(
        event=candidate.event,
        section=candidate.section,
        item_ids=tuple(item.id for item in candidate.items),
    )
