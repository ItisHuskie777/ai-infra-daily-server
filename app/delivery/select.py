import math
from collections import Counter
from collections.abc import Container
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from typing import NamedTuple

from app import settings
from app.models import DigestSection
from app.models import DigestStyle
from app.models import StoryTier
from app.models import Topic
from app.pipeline import _words
from app.pipeline import recommend

_NEUTRAL_WEIGHT = 1.0
_PLACES = {section: place for place, section in enumerate(DigestSection)}
_NO_EVENTS: frozenset[str] = frozenset()
# What a keyword of the reader is worth, as in the scoring without the model.
_KEYWORD_BONUS = 0.15
_KEYWORD_PENALTY = 0.25


# Every reader meets every entry of an edition, so these are tuples and sets and not
# models.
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
    # As `_words.text_of` makes it.
    keywords_text: str
    title_key: str
    item_ids: frozenset[str]
    # The items that are a report and not a comment on one.
    report_ids: frozenset[str]
    has_voice: bool
    is_community_only: bool
    # Events that tell this story, in this edition or an earlier one: who had one of
    # them has had this.
    repeats: frozenset[str] = _NO_EVENTS
    # Events of whose story this is the next turn.
    continues: frozenset[str] = _NO_EVENTS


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
    # With the events that were told under each.
    title_keys: Mapping[str, frozenset[str]] = field(default_factory=dict)
    # Events received with a summary that is no longer stored.
    event_ids: frozenset[str] = frozenset()
    # Every event received.
    received: frozenset[str] = frozenset()


class Placement(NamedTuple):
    """`position` counts from 0 in the order of the mail: the top stories by score, then
    the brief ones by section. `rank` counts from 0 too, with the brief stories by score
    as well: a mail that has to be shorter loses the highest rank first."""

    entry: Entry
    position: int
    tier: StoryTier
    rank: int


@dataclass(frozen=True, slots=True)
class Choice:
    placements: tuple[Placement, ...]
    # The first of the top stories, for the subject.
    lead: Entry | None


class _Ranked(NamedTuple):
    score: float
    entry: Entry
    # The reader's weight for its topics.
    affinity: float


class _Reader:
    """The taste of one reader, ready to be asked about every entry."""

    __slots__ = ("_affinities", "_avoided", "_liked", "_strongest", "_taste")

    def __init__(self, taste: Taste) -> None:
        self._taste = taste
        self._affinities: dict[tuple[Topic, ...], float] = {}
        self._liked = [_words.needles(word) for word in taste.liked_words]
        self._avoided = [_words.needles(word) for word in taste.avoided_words]

        # NOTE: Weights compare topics with each other. Who turns every topic down has
        # said nothing about any, and must not end up with an empty digest.
        self._strongest = min(
            _NEUTRAL_WEIGHT,
            max(taste.topic_weights.get(topic, _NEUTRAL_WEIGHT) for topic in Topic),
        )

    def _affinity(self, topics: tuple[Topic, ...]) -> float:
        found = self._affinities.get(topics)

        if found is None:
            found = (
                recommend.topic_affinity(topics, self._taste.topic_weights)
                / self._strongest
            )

            self._affinities[topics] = found

        return found

    def _source_weights(self, entry: Entry) -> tuple[float, float] | None:
        """The best weight among the sources the reader has not muted, and the best of
        the reader's own; None when all are muted."""

        best = own = 0.0

        for source_id, weight in entry.sources:
            if source_id in self._taste.muted_sources:
                continue

            set_by_reader = self._taste.source_weights.get(source_id, _NEUTRAL_WEIGHT)
            best = max(best, weight * set_by_reader)
            own = max(own, set_by_reader)

        return None if own == 0 else (best, own)

    def rank(self, entry: Entry) -> _Ranked | None:
        """None for an entry that does not matter to the reader."""

        text = entry.keywords_text
        relevance = entry.relevance
        floor = settings.MIN_READER_RELEVANCE

        if self._liked and (liked := _matches(self._liked, text)):
            relevance += _KEYWORD_BONUS * liked
            # The reader has asked for it by name.
            floor /= 2

        # Most entries end here, before the questions that take longer.
        if relevance < floor:
            return None

        if self._avoided:
            relevance -= _KEYWORD_PENALTY * _matches(self._avoided, text)

        relevance = min(1.0, relevance)
        affinity = self._affinity(entry.topics)

        # NOTE: A weight can turn a story away and cannot bring in one that is no news;
        # a weight above the neutral one moves the order and the share of a section. Of
        # the weights of the topics and the source the lower one decides: one click on
        # "less" moves both, and must not count twice.
        if relevance * min(affinity, _NEUTRAL_WEIGHT) < floor:
            return None

        weights = self._source_weights(entry)

        if weights is None:
            return None

        best, own = weights

        if own < _NEUTRAL_WEIGHT and (
            relevance * max(own, settings.TOPIC_WEIGHT_MIN) < floor
        ):
            return None

        return _Ranked(relevance * best * affinity * entry.factor, entry, affinity)


def _matches(words: Sequence[tuple[str, ...]], text: str) -> int:
    count = 0

    for needles in words:
        for needle in needles:
            if needle in text:
                count += 1

                break

    return count


def score(entry: Entry, taste: Taste) -> float:
    """0 for an entry that the reader does not get at all."""

    ranked = _Reader(taste).rank(entry)

    return 0.0 if ranked is None else ranked.score


def is_new(entry: Entry, history: History) -> bool:
    """A story the reader had comes back only when it has enough new items, or a new
    report, and has been written again since."""

    if (
        (entry.event_id, entry.summary_signature) in history.summaries
        or entry.event_id in history.event_ids
        # A late report with the old headline can lend it to the next turn.
        or (
            entry.title_key in history.title_keys
            and not history.title_keys[entry.title_key] <= entry.continues
        )
        or not entry.repeats.isdisjoint(history.received)
    ):
        return False

    unsent = entry.item_ids - history.item_ids

    if len(unsent) == len(entry.item_ids):
        return True

    return len(unsent) >= settings.FOLLOW_UP_MIN_NEW_ITEMS or not (
        entry.report_ids.isdisjoint(unsent)
    )


def _turns_from(
    first: _Ranked,
    similar: Mapping[str, frozenset[str]],
    *,
    next_turns: Mapping[str, _Ranked],
    held_back: Container[str],
) -> list[_Ranked]:
    """The entry and the turns of its story that came after it, of those that the reader
    can get. Where two are the next turn, the better one is."""

    turns = [first]
    passed = {first.entry.event_id}

    while True:
        event_id = turns[-1].entry.event_id

        following = [
            next_turns[other]
            for other in similar.get(event_id, ())
            if other in next_turns
            and other not in held_back
            and other not in passed
            and event_id in next_turns[other].entry.continues
        ]

        if len(following) == 0:
            return turns

        turns.append(min(following, key=_by_score))
        passed.add(turns[-1].entry.event_id)


def _without_repeats(
    ranked: Sequence[_Ranked], similar: Mapping[str, frozenset[str]]
) -> list[_Ranked]:
    """Walking down the ranking, an entry that tells the story of one already kept is
    dropped. The latest turn of a story takes the place that an earlier one has
    earned."""

    next_turns = {c.entry.event_id: c for c in ranked if c.entry.continues}
    continued = _NO_EVENTS.union(*(c.entry.continues for c in next_turns.values()))
    kept: list[_Ranked] = []
    held_back: set[str] = set()

    for candidate in ranked:
        event_id = candidate.entry.event_id

        if event_id in held_back:
            continue

        if event_id not in continued:
            kept.append(candidate)
            held_back.update(similar.get(event_id, ()))

            continue

        turns = _turns_from(
            candidate, similar, next_turns=next_turns, held_back=held_back
        )

        kept.append(turns[-1]._replace(score=candidate.score))

        for turn in turns:
            told = turn.entry.event_id
            held_back.update((told, *similar.get(told, ())))

    return kept


def _section_share(candidate: _Ranked, limit: int) -> float:
    """More for a section whose topics the reader wants more of."""

    share = limit * settings.DIGEST_SECTION_SHARE

    return share * max(_NEUTRAL_WEIGHT, candidate.affinity)


def _source_limit(limit: int) -> int:
    """One source can have two stories of the first rank on one day."""

    return max(2, math.ceil(limit * settings.DIGEST_SOURCE_SHARE))


def _prefer_variety(
    queue: Sequence[_Ranked], *, limit: int
) -> tuple[list[_Ranked], list[_Ranked]]:
    """In the order given: what a selection of `limit` can take without giving one
    section, one source or the forums more than their share, and the rest."""

    preferred: list[_Ranked] = []
    overflow: list[_Ranked] = []
    per_section: dict[DigestSection, int] = {}
    per_source: dict[str | None, int] = {}
    of_forums = 0
    source_limit = _source_limit(limit)
    forum_limit = math.ceil(limit * settings.DIGEST_COMMUNITY_SHARE)

    for place, candidate in enumerate(queue):
        if len(preferred) == limit:
            overflow.extend(queue[place:])

            break

        entry = candidate.entry
        in_section = per_section.get(entry.section, 0)
        led = per_source.get(entry.lead_source_id, 0)

        if (
            in_section >= _section_share(candidate, limit)
            or led >= source_limit
            or (entry.is_community_only and of_forums >= forum_limit)
        ):
            overflow.append(candidate)

            continue

        per_section[entry.section] = in_section + 1
        per_source[entry.lead_source_id] = led + 1
        of_forums += entry.is_community_only
        preferred.append(candidate)

    return preferred, overflow


def _up_to_a_number_per_section(
    queue: Sequence[_Ranked], *, top: Sequence[_Ranked], limit: int
) -> list[_Ranked]:
    counts = Counter(candidate.entry.section for candidate in top)
    chosen: list[_Ranked] = []

    for candidate in queue:
        section = candidate.entry.section

        if len(chosen) == limit:
            break

        if counts[section] < settings.DIGEST_LONG_PER_SECTION:
            counts[section] += 1
            chosen.append(candidate)

    return chosen


def _with_voice_share(
    brief: Sequence[_Ranked],
    reserve: Sequence[_Ranked],
    *,
    top: Sequence[_Ranked],
    limit: int,
    within_section: bool,
) -> list[_Ranked]:
    """Entries with an individual voice take the last places of others until they have
    their share of the whole digest. One of a section or a source that has its own share
    already takes the place of another of the same."""

    chosen = list(brief)
    total = len(top) + len(chosen)
    shown = [candidate.entry for candidate in (*top, *chosen)]
    voices = sum(entry.has_voice for entry in shown)
    missing = math.ceil(total * settings.INDIVIDUAL_VOICE_MIN_SHARE) - voices

    if missing <= 0:
        return chosen

    sections = Counter(entry.section for entry in shown)
    sources = Counter(entry.lead_source_id for entry in shown)
    source_limit = _source_limit(limit)

    for candidate in reserve:
        if missing <= 0:
            break

        entry = candidate.entry

        is_section_full = within_section or sections[entry.section] >= _section_share(
            candidate, limit
        )

        is_source_full = sources[entry.lead_source_id] >= source_limit

        place = next(
            (
                index
                for index in range(len(chosen) - 1, -1, -1)
                if not (other := chosen[index].entry).has_voice
                and (not is_section_full or other.section is entry.section)
                and (not is_source_full or other.lead_source_id == entry.lead_source_id)
            ),
            None,
        )

        if place is None:
            continue

        other = chosen[place].entry
        sections[other.section] -= 1
        sources[other.lead_source_id] -= 1
        sections[entry.section] += 1
        sources[entry.lead_source_id] += 1
        chosen[place] = candidate
        missing -= 1

    return chosen


def _tiers(
    ranked: Sequence[_Ranked], style: DigestStyle
) -> tuple[list[_Ranked], list[_Ranked]]:
    """The top stories and the brief ones, neither in the order of the mail."""

    limit = settings.DIGEST_MAX_STORIES[style]
    preferred, overflow = _prefer_variety(ranked, limit=limit)

    first, second = _prefer_variety(
        [*preferred, *overflow], limit=settings.DIGEST_TOP_STORIES[style]
    )

    top = [*first, *second][: settings.DIGEST_TOP_STORIES[style]]
    is_long = style is DigestStyle.DEEP
    placed = {candidate.entry.event_id for candidate in top}
    left = [c for c in preferred if c.entry.event_id not in placed]
    rest = [*left, *(c for c in overflow if c.entry.event_id not in placed)]

    brief = (
        _up_to_a_number_per_section(rest, top=top, limit=limit - len(top))
        if is_long
        else rest[: limit - len(top)]
    )

    placed.update(candidate.entry.event_id for candidate in brief)

    reserve = [
        candidate
        for candidate in rest
        if candidate.entry.has_voice and candidate.entry.event_id not in placed
    ]

    return top, _with_voice_share(
        brief, reserve, top=top, limit=limit, within_section=is_long
    )


def _by_score(candidate: _Ranked) -> tuple[float, str]:
    return -candidate.score, candidate.entry.event_id


def choose(
    entries: Sequence[Entry],
    *,
    similar: Mapping[str, frozenset[str]],
    unpublished: Container[str],
    taste: Taste,
    history: History,
) -> Choice:
    reader = _Reader(taste)

    ranked = [
        candidate
        for entry in entries
        if (candidate := reader.rank(entry)) is not None
        and entry.event_id not in unpublished
        and is_new(entry, history)
    ]

    ranked.sort(key=_by_score)
    top, brief = _tiers(_without_repeats(ranked, similar), taste.style)
    top.sort(key=_by_score)
    brief.sort(key=_by_score)
    ranks = {c.entry.event_id: rank for rank, c in enumerate([*top, *brief])}

    brief.sort(
        key=lambda candidate: (_PLACES[candidate.entry.section], *_by_score(candidate))
    )

    placements = [
        Placement(
            c.entry,
            place,
            StoryTier.TOP if place < len(top) else StoryTier.BRIEF,
            ranks[c.entry.event_id],
        )
        for place, c in enumerate([*top, *brief])
    ]

    return Choice(
        placements=tuple(placements), lead=top[0].entry if len(top) > 0 else None
    )
