import math
from collections.abc import Sequence

from app import settings
from app.models import DigestEventPlacement
from app.models import DigestSection
from app.models import DigestStyle
from app.models import EventWithItems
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
    community_only: bool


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


def fresh_events(
    events: Sequence[EventWithItems],
    already_sent_item_ids: set[str],
    sent_title_keys: set[str],
) -> list[EventWithItems]:
    """Events reduced to their unsent items (FR2.2); an item whose headline was already
    sent counts as sent. An event that was partly sent before is a follow-up and
    returns only with enough new material: a new primary or media report, or several
    new items; a single repost does not bring a story back."""

    fresh: list[EventWithItems] = []

    for event in events:
        unsent = tuple(
            item
            for item in event.items
            if item.id not in already_sent_item_ids
            and title_key(item.title) not in sent_title_keys
        )

        if len(unsent) == 0:
            continue

        is_follow_up = len(unsent) < len(event.items)

        substantial = len(unsent) >= settings.FOLLOW_UP_MIN_NEW_ITEMS or any(
            item.kind in _items.REPORT_KINDS for item in unsent
        )

        if is_follow_up and not substantial:
            continue

        fresh.append(event.model_copy(update={"items": unsent}))

    return fresh


def _prefer_variety(candidates: Sequence[_Candidate]) -> list[_Candidate]:
    """Rank order, except that forum-only events (Reddit, Hacker News) beyond a few,
    and more than two events led by the same source, move to the back: they still
    fill a category that has nothing better, but never push out a report."""

    preferred: list[_Candidate] = []
    overflow: list[_Candidate] = []
    community = 0
    per_source: dict[str, int] = {}

    for candidate in candidates:
        source = candidate.items[0].source_id

        too_many_forum = (
            candidate.community_only
            and community >= settings.COMMUNITY_EVENTS_PER_CATEGORY
        )

        too_many_from_source = (
            per_source.get(source, 0) >= settings.EVENTS_PER_SOURCE_PER_CATEGORY
        )

        if too_many_forum or too_many_from_source:
            overflow.append(candidate)

            continue

        community += candidate.community_only
        per_source[source] = per_source.get(source, 0) + 1
        preferred.append(candidate)

    return [*preferred, *overflow]


def _by_section(
    candidates: Sequence[_Candidate],
) -> dict[DigestSection, list[_Candidate]]:
    queues: dict[DigestSection, list[_Candidate]] = {}

    for candidate in candidates:
        queues.setdefault(candidate.section, []).append(candidate)

    return queues


def _to_candidate(
    event: RankedEvent,
    rank: int,
    *,
    already_sent_item_ids: set[str],
) -> _Candidate | None:
    items = sorted(
        (item for item in event.items if item.id not in already_sent_item_ids),
        key=_item_order,
    )

    if len(items) == 0:
        return None

    return _Candidate(
        rank=rank,
        event=event,
        items=tuple(items),
        section=section_for(event.topics),
        has_voice=any(item.kind in _VOICE_KINDS for item in items),
        community_only=all(item.kind is ItemKind.DISCUSSION for item in items),
    )


def _is_pinned(candidate: _Candidate, pinned_thread_ids: set[str]) -> bool:
    thread = candidate.event.thread

    return thread is not None and (thread.pinned or thread.id in pinned_thread_ids)


def _pick_with_voice_share(
    candidates: Sequence[_Candidate], *, limit: int, pinned_thread_ids: set[str]
) -> list[_Candidate]:
    """The first `limit` candidates in the order given, with pinned threads always
    kept (FR4.2) and voice events swapped in from below the cut until their share is
    met (FR5.2); the result keeps the order given, so preferred events lead."""

    pinned = [c for c in candidates if _is_pinned(c, pinned_thread_ids)]
    others = [c for c in candidates if not _is_pinned(c, pinned_thread_ids)]
    budget = max(0, limit - len(pinned))
    selected = others[:budget]
    reserve = [candidate for candidate in others[budget:] if candidate.has_voice]
    minimum_voice = math.ceil(limit * settings.INDIVIDUAL_VOICE_MIN_SHARE)
    voice_count = sum(1 for candidate in [*pinned, *selected] if candidate.has_voice)

    while voice_count < minimum_voice and len(reserve) > 0:
        replaceable = [
            index for index, candidate in enumerate(selected) if not candidate.has_voice
        ]

        if len(replaceable) == 0:
            break

        selected[replaceable[-1]] = reserve.pop(0)
        voice_count += 1

    order = {candidate.event.id: index for index, candidate in enumerate(candidates)}

    return sorted([*pinned, *selected], key=lambda candidate: order[candidate.event.id])


def select_for_digest(
    ranked: Sequence[RankedEvent],
    *,
    style: DigestStyle,
    already_sent_item_ids: set[str],
    pinned_thread_ids: set[str],
    spare: int = 0,
) -> list[DigestEventPlacement]:
    """Pure assignment of ranked events to digest categories: each category gets its
    best events up to the style's per-category budget plus `spare`, so no single
    category fills the digest (FR5.6) and the editor review has room to merge and
    drop stories before `trim_to_budget`. Off-topic events below the minimum score are
    left out. Items already sent are removed first, so an event with nothing new is
    dropped entirely (FR2.2, FR5.2)."""

    candidates = [
        candidate
        for rank, event in enumerate(ranked)
        if event.relevance_score >= settings.MIN_RECOMMENDATION_SCORE
        and (
            candidate := _to_candidate(
                event, rank, already_sent_item_ids=already_sent_item_ids
            )
        )
        is not None
    ]

    # NOTE: Each category stays in preference order (reports first, overflow last),
    # so `trim_to_budget` cuts the overflow rather than a lower-ranked report.
    chosen = [
        candidate
        for queue in _by_section(candidates).values()
        for candidate in _pick_with_voice_share(
            _prefer_variety(queue),
            limit=settings.DIGEST_EVENTS_PER_CATEGORY[style] + spare,
            pinned_thread_ids=pinned_thread_ids,
        )
    ]

    return _numbered([_to_placement(candidate) for candidate in chosen])


def best_of_sections(
    events: Sequence[RankedEvent], *, limit: int
) -> dict[DigestSection, list[DigestEventPlacement]]:
    """The best `limit` events of each category, best first, with the share of
    individual voices. Unlike a digest this is a stock that digests are cut from, so
    the rules on variety, which are about one reader's page, are not applied."""

    candidates = [
        candidate
        for rank, event in enumerate(events)
        if (candidate := _to_candidate(event, rank, already_sent_item_ids=set()))
        is not None
    ]

    return {
        section: [
            _to_placement(candidate)
            for candidate in _pick_with_voice_share(
                queue, limit=limit, pinned_thread_ids=set()
            )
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
        position=0,
        item_ids=tuple(item.id for item in candidate.items),
    )


def _numbered(placements: Sequence[DigestEventPlacement]) -> list[DigestEventPlacement]:
    positions: dict[DigestSection, int] = {}
    numbered: list[DigestEventPlacement] = []

    for placement in placements:
        position = positions.get(placement.section, 0)
        positions[placement.section] = position + 1
        numbered.append(placement.model_copy(update={"position": position}))

    return numbered


def _has_voice(placement: DigestEventPlacement) -> bool:
    return any(item.kind in _VOICE_KINDS for item in _items.chosen_items(placement))


def _in_pinned_thread(placement: DigestEventPlacement) -> bool:
    thread = placement.event.thread

    return thread is not None and thread.pinned


def _cut(
    entries: Sequence[DigestEventPlacement], budget: int
) -> list[DigestEventPlacement]:
    """One category cut back to its budget from the end, passing over pinned threads
    (FR4.2) and over the voice events its share still needs (FR5.2): the selection put
    both at the end of the category, where a plain cut would remove them first."""

    excess = len(entries) - budget
    minimum_voice = math.ceil(budget * settings.INDIVIDUAL_VOICE_MIN_SHARE)
    voices = sum(1 for entry in entries if _has_voice(entry))
    dropped: set[int] = set()

    for index in range(len(entries) - 1, -1, -1):
        if excess <= 0:
            break

        entry = entries[index]

        if _in_pinned_thread(entry):
            continue

        if _has_voice(entry):
            if voices <= minimum_voice:
                continue

            voices -= 1

        dropped.add(index)
        excess -= 1

    # NOTE: With more pinned threads and needed voices than places, the budget wins
    # over the share; only pinned threads may take a category past its budget.
    for index in range(len(entries) - 1, -1, -1):
        if excess <= 0:
            break

        if index not in dropped and not _in_pinned_thread(entries[index]):
            dropped.add(index)
            excess -= 1

    return [entry for index, entry in enumerate(entries) if index not in dropped]


def trim_to_budget(
    placements: Sequence[DigestEventPlacement], *, style: DigestStyle
) -> list[DigestEventPlacement]:
    """Cuts each category back to the style's budget, keeping the order given, the
    pinned threads and the share of individual voices."""

    budget = settings.DIGEST_EVENTS_PER_CATEGORY[style]
    by_section: dict[DigestSection, list[DigestEventPlacement]] = {}

    for placement in placements:
        by_section.setdefault(placement.section, []).append(placement)

    kept = {
        placement.event.id
        for entries in by_section.values()
        for placement in _cut(entries, budget)
    }

    return _numbered(
        [placement for placement in placements if placement.event.id in kept]
    )
