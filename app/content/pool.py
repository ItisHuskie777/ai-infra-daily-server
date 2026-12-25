from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Sequence

from app import settings
from app.models import DigestEventPlacement
from app.models import EventWithItems
from app.models import Model
from app.models import RankedEvent
from app.models import Topic
from app.pipeline import select

# A keyword has to be found again at delivery in `EntrySignals.keywords_text`, where a
# headline comes first. What is matched here leaves room for it.
_TEXT_LIMIT = 390
_HEADLINE_LIMIT = 209


class Pool(Model):
    # Best first.
    entries: tuple[DigestEventPlacement, ...]
    # Keywords that match an event of the window and none of the pool.
    keywords_not_admitted: int


class _Places:
    """The ids admitted so far, up to a number."""

    __slots__ = ("_limit", "taken")

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self.taken: set[str] = set()

    def admit(self, event_ids: Iterable[str], *, at_most: int | None = None) -> None:
        end = self._limit

        if at_most is not None:
            end = min(end, len(self.taken) + at_most)

        for event_id in event_ids:
            if len(self.taken) >= end:
                return

            self.taken.add(event_id)


def match_text(event: EventWithItems, topics: Sequence[Topic]) -> str:
    """What a reader's keyword is looked for in: the topics and the titles."""

    titles = dict.fromkeys([event.title, *(item.title for item in event.items)])
    words = [*(topic.value.replace("_", " ") for topic in topics), *titles]

    return " ".join(" ".join(words).split()).lower()[:_TEXT_LIMIT]


def keywords_text(headline: str, event: EventWithItems, topics: Sequence[Topic]) -> str:
    return f"{headline.lower()[:_HEADLINE_LIMIT]} {match_text(event, topics)}"


def _in_turns(queues: Iterable[Sequence[str]]) -> Iterator[str]:
    """The first of every queue, then the second of every queue, and so on, so that a
    limit takes the same from each."""

    waiting = [list(queue) for queue in queues]

    for position in range(max(map(len, waiting), default=0)):
        for queue in waiting:
            if position < len(queue):
                yield queue[position]


def build(events: Sequence[RankedEvent], keywords: Sequence[str]) -> Pool:
    """The events an edition is made from; `events` are best first and `keywords` most
    common first. Places are given in this order: to keywords the places reserved for
    them, to every topic its floor, to the sections in turn, and what is left to the
    topics again. A keyword brings in an event however low it scores, since it is there
    for the readers the general score does not serve."""

    worthy = [
        event
        for event in events
        if event.relevance_score >= settings.MIN_RECOMMENDATION_SCORE
    ]

    texts = {event.id: match_text(event, event.topics) for event in events}

    matches = {
        keyword: [event_id for event_id, text in texts.items() if keyword in text]
        for keyword in {word.strip().lower(): None for word in keywords}
        if keyword != ""
    }

    of_topic = {
        topic: [event.id for event in worthy if topic in event.topics]
        for topic in Topic
    }

    best = select.best_of_sections(worthy, limit=settings.POOL_PER_SECTION)
    places = _Places(settings.POOL_MAX_EVENTS)
    places.admit(_in_turns(matches.values()), at_most=settings.POOL_KEYWORD_SLOTS)

    places.admit(
        _in_turns(ids[: settings.POOL_TOPIC_FLOOR] for ids in of_topic.values())
    )

    places.admit(
        _in_turns([entry.event.id for entry in entries] for entries in best.values())
    )

    places.admit(_in_turns(ids[: settings.POOL_PER_TOPIC] for ids in of_topic.values()))

    return Pool(
        entries=tuple(
            select.reordered(
                DigestEventPlacement(
                    event=event,
                    section=select.section_for(event.topics),
                    position=0,
                    item_ids=(),
                )
            )
            for event in events
            if event.id in places.taken
        ),
        keywords_not_admitted=sum(
            1 for ids in matches.values() if ids and places.taken.isdisjoint(ids)
        ),
    )
