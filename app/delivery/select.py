# NOTE: Which entries of an edition one reader gets, and in what order.
#
# It runs for every reader over the whole edition, so it works on tuples, dictionaries
# and sets. The rules are those of `app/pipeline/select.py` and `recommend.py`, applied
# to one reader's taste, history and sources.

import math
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from typing import NamedTuple

from app import settings
from app.models import DigestSection
from app.models import DigestStyle
from app.models import Topic
from app.pipeline import recommend

_NEUTRAL_WEIGHT = 1.0
# What a keyword of the reader is worth, as in the scoring without the model.
_KEYWORD_BONUS = 0.15
_KEYWORD_PENALTY = 0.25


class Entry(NamedTuple):
    """What the choice needs to know of an entry."""

    event_id: str
    summary_signature: str
    section: DigestSection
    topics: tuple[Topic, ...]
    relevance: float
    # Coverage, freshness and substance: the same for every reader.
    factor: float
    # The sources and their global weights.
    sources: tuple[tuple[str, float], ...]
    lead_source_id: str | None
    keywords_text: str
    title_key: str
    item_ids: frozenset[str]
    # The items that are a report and not a comment on one.
    report_ids: frozenset[str]
    has_voice: bool
    is_community_only: bool


@dataclass(frozen=True, slots=True)
class Taste:
    style: DigestStyle
    topic_weights: Mapping[Topic, float]
    liked_words: tuple[str, ...]
    avoided_words: tuple[str, ...]
    muted_sources: frozenset[str]
    source_weights: Mapping[str, float]


@dataclass(frozen=True, slots=True)
class History:
    """What the reader has received within the lookback."""

    summaries: frozenset[tuple[str, str]] = frozenset()
    item_ids: frozenset[str] = frozenset()
    title_keys: frozenset[str] = frozenset()
    # Events received with a summary that is no longer stored.
    event_ids: frozenset[str] = frozenset()


class Placement(NamedTuple):
    entry: Entry
    position: int


@dataclass(frozen=True, slots=True)
class Choice:
    placements: tuple[Placement, ...]
    # The entry with the highest score, for the subject.
    lead: Entry | None


def _source_weight(entry: Entry, taste: Taste) -> float | None:
    """The best weight among the sources the reader has not muted, or None when all
    are muted."""

    best: float | None = None

    for source_id, weight in entry.sources:
        if source_id in taste.muted_sources:
            continue

        weighted = weight * taste.source_weights.get(source_id, _NEUTRAL_WEIGHT)

        if best is None or weighted > best:
            best = weighted

    return best


def _relevance(entry: Entry, taste: Taste) -> float:
    if not taste.liked_words and not taste.avoided_words:
        return entry.relevance

    text = entry.keywords_text
    liked = sum(word in text for word in taste.liked_words)
    avoided = sum(word in text for word in taste.avoided_words)

    return min(
        1.0,
        max(
            0.0,
            entry.relevance + _KEYWORD_BONUS * liked - _KEYWORD_PENALTY * avoided,
        ),
    )


def score(entry: Entry, taste: Taste) -> float:
    weight = _source_weight(entry, taste)

    if weight is None:
        return 0.0

    return (
        _relevance(entry, taste)
        * weight
        * recommend.topic_affinity(entry.topics, taste.topic_weights)
        * entry.factor
    )


def is_new(entry: Entry, history: History) -> bool:
    """A story the reader had comes back only when it has enough new items, or a new
    report, and has been written again since."""

    if (
        (entry.event_id, entry.summary_signature) in history.summaries
        or entry.event_id in history.event_ids
        or entry.title_key in history.title_keys
    ):
        return False

    unsent = entry.item_ids - history.item_ids

    if len(unsent) == len(entry.item_ids):
        return True

    return len(unsent) >= settings.FOLLOW_UP_MIN_NEW_ITEMS or not (
        entry.report_ids.isdisjoint(unsent)
    )


def _without_repeats(
    ranked: Sequence[Entry], similar: Mapping[str, frozenset[str]]
) -> list[Entry]:
    """Walking down the ranking, an entry that tells the story of one already kept is
    dropped."""

    kept: list[Entry] = []
    held_back: set[str] = set()

    for entry in ranked:
        if entry.event_id in held_back:
            continue

        kept.append(entry)
        held_back.update(similar.get(entry.event_id, ()))

    return kept


def _prefer_variety(queue: Sequence[Entry]) -> list[Entry]:
    """In the order given, but entries from forums alone, and entries led by one
    source, go to the back once a category has a few of them."""

    preferred: list[Entry] = []
    overflow: list[Entry] = []
    community = 0
    per_source: dict[str | None, int] = {}

    for entry in queue:
        led = per_source.get(entry.lead_source_id, 0)

        if (
            entry.is_community_only
            and community >= settings.COMMUNITY_EVENTS_PER_CATEGORY
        ) or led >= settings.EVENTS_PER_SOURCE_PER_CATEGORY:
            overflow.append(entry)

            continue

        community += entry.is_community_only
        per_source[entry.lead_source_id] = led + 1
        preferred.append(entry)

    return [*preferred, *overflow]


def _with_voice_share(queue: Sequence[Entry], *, limit: int) -> list[Entry]:
    """The first `limit`, in which entries with an individual voice take the last
    places of others until they have their share."""

    chosen = set(range(min(limit, len(queue))))
    voices = sum(queue[index].has_voice for index in chosen)
    wanted = math.ceil(limit * settings.INDIVIDUAL_VOICE_MIN_SHARE)
    reserve = [index for index in range(limit, len(queue)) if queue[index].has_voice]
    replaceable = [index for index in sorted(chosen) if not queue[index].has_voice]

    for index in reserve[: max(0, wanted - voices)]:
        if not replaceable:
            break

        chosen.remove(replaceable.pop())
        chosen.add(index)

    return [queue[index] for index in sorted(chosen)]


def choose(
    entries: Sequence[Entry],
    *,
    similar: Mapping[str, frozenset[str]],
    unpublished: frozenset[str],
    taste: Taste,
    history: History,
) -> Choice:
    scored = [
        (score(entry, taste), entry)
        for entry in entries
        if entry.event_id not in unpublished and is_new(entry, history)
    ]

    ranked = [
        entry
        for _, entry in sorted(
            (pair for pair in scored if pair[0] >= settings.MIN_RECOMMENDATION_SCORE),
            key=lambda pair: (-pair[0], pair[1].event_id),
        )
    ]

    queues: dict[DigestSection, list[Entry]] = {}

    for entry in _without_repeats(ranked, similar):
        queues.setdefault(entry.section, []).append(entry)

    limit = settings.DIGEST_EVENTS_PER_CATEGORY[taste.style]

    placements = [
        Placement(entry, position)
        for section in DigestSection
        if section in queues
        for position, entry in enumerate(
            _with_voice_share(_prefer_variety(queues[section]), limit=limit)
        )
    ]

    chosen = {placement.entry.event_id for placement in placements}

    return Choice(
        placements=tuple(placements),
        lead=next((entry for entry in ranked if entry.event_id in chosen), None),
    )
