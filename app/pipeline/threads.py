from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta
from datetime import tzinfo

import numpy

from app import logging
from app import settings
from app.context import StageContext
from app.models import Event
from app.models import Thread
from app.pipeline.embed import build_embedding_text
from app.result import is_error
from app.vectors import Vector

logger = logging.get_logger(__name__)


class _Candidates:
    """The threads an event can join, as one matrix that grows with the threads this
    run makes: thousands of threads are compared with every new event."""

    __slots__ = ("_ids", "_matrix")

    def __init__(self) -> None:
        self._ids: list[str] = []
        self._matrix: Vector = numpy.zeros((0, 0), dtype=numpy.float32)

    def add(self, thread_id: str, vector: Vector) -> None:
        count = len(self._ids)

        if count == len(self._matrix):
            grown = numpy.zeros((max(256, 2 * count), len(vector)), numpy.float32)
            grown[:count] = self._matrix[:count] if count > 0 else 0
            self._matrix = grown

        self._matrix[count] = vector
        self._ids.append(thread_id)

    def nearest(self, vector: Vector) -> str | None:
        """The first of equals wins."""

        if len(self._ids) == 0:
            return None

        scores = self._matrix[: len(self._ids)] @ vector
        best = int(numpy.argmax(scores))

        if scores[best] < settings.THREAD_SIMILARITY_THRESHOLD:
            return None

        return self._ids[best]


class _LinkState:
    __slots__ = ("candidates", "continuations", "linked", "threads", "vectors", "zone")

    def __init__(self, zone: tzinfo) -> None:
        self.zone = zone
        self.threads: dict[str, Thread] = {}
        self.candidates = _Candidates()
        # Of the events that are in no thread yet.
        self.vectors: dict[str, Vector] = {}
        self.linked = 0
        self.continuations = 0


def thread_id_for(event_id: str) -> str:
    return f"thr-{event_id.removeprefix('evt-')}"


def touch_thread(thread: Thread, event: Event, *, zone: tzinfo) -> Thread:
    """Moves the thread's last activity to the event's time; a later local date counts
    as a new day of the story (FR4.1). An event older than the thread's last activity
    adds no day."""

    # NOTE: ISO dates order as text.
    is_new_day = _local_date(event.updated_at, zone) > _local_date(
        thread.last_seen_at, zone
    )

    return thread.model_copy(
        update={
            "last_seen_at": max(event.updated_at, thread.last_seen_at),
            "day_count": thread.day_count + 1 if is_new_day else thread.day_count,
        }
    )


def _local_date(moment: datetime, zone: tzinfo) -> str:
    return moment.astimezone(zone).date().isoformat()


async def _load_events(ctx: StageContext, event_ids: Sequence[str]) -> list[Event]:
    wanted = list(dict.fromkeys(event_ids))
    found = await ctx.events.find_many(wanted)

    for event_id in wanted:
        if event_id not in found:
            logger.warning("Event to link was not found.", extra={"event_id": event_id})

    return [found[event_id] for event_id in wanted if event_id in found]


async def _load_thread(
    ctx: StageContext, state: _LinkState, thread_id: str
) -> Thread | None:
    cached = state.threads.get(thread_id)

    if cached is not None:
        return cached

    found = await ctx.threads.find_by_id(thread_id)

    if is_error(found):
        return None

    state.threads[thread_id] = found

    return found


async def _attach(
    ctx: StageContext,
    state: _LinkState,
    event: Event,
    thread: Thread,
    *,
    continuation: bool,
) -> None:
    touched = touch_thread(thread, event, zone=state.zone)
    await ctx.threads.update(touched)
    state.threads[touched.id] = touched

    if event.thread_id != touched.id:
        await ctx.events.update(event.model_copy(update={"thread_id": touched.id}))

    state.linked += 1

    if continuation:
        state.continuations += 1


async def _embed_event(ctx: StageContext, state: _LinkState, event: Event) -> Vector:
    """The centroid item's stored vector when there is one, which spares a model call
    per event; otherwise the event text is embedded."""

    stored = state.vectors.get(event.id)

    if stored is not None:
        return stored

    centroid = (
        []
        if event.centroid_item_id is None
        else await ctx.items.find_by_ids([event.centroid_item_id])
    )

    text = event.title if len(centroid) == 0 else build_embedding_text(centroid[0])
    vectors = await ctx.embeddings.embed([text])

    return vectors[0]


async def _load_active_candidates(ctx: StageContext, state: _LinkState) -> None:
    """Uses stored vectors; only a thread without one has its title embedded."""

    since = inactive_since(ctx.clock.now())
    stored = await ctx.events.latest_thread_vectors(seen_since=since)
    missing: list[Thread] = []

    for thread in await ctx.threads.list_active(since=since):
        state.threads.setdefault(thread.id, thread)
        vector = stored.get(thread.id)

        if vector is None:
            missing.append(thread)
        else:
            state.candidates.add(thread.id, vector)

    vectors = await ctx.embeddings.embed([thread.title for thread in missing])

    for thread, vector in zip(missing, vectors, strict=True):
        state.candidates.add(thread.id, vector)


def inactive_since(now: datetime) -> datetime:
    """Threads not seen since this moment are no longer active (FR4.2)."""

    return now - timedelta(days=settings.THREAD_INACTIVE_DAYS)


async def _create_thread_for(
    ctx: StageContext, state: _LinkState, event: Event, vector: Vector
) -> None:
    thread_id = thread_id_for(event.id)
    existing = await _load_thread(ctx, state, thread_id)

    # NOTE: An existing row means an earlier attempt created the thread; reuse it.
    if existing is not None:
        await _attach(ctx, state, event, existing, continuation=False)
        state.candidates.add(thread_id, vector)

        return

    thread = Thread(
        id=thread_id,
        title=event.title,
        first_seen_at=event.updated_at,
        last_seen_at=event.updated_at,
        day_count=1,
    )

    await ctx.threads.create(thread)
    await ctx.events.update(event.model_copy(update={"thread_id": thread_id}))
    state.threads[thread_id] = thread
    state.candidates.add(thread_id, vector)
    state.linked += 1


async def _link_by_similarity(
    ctx: StageContext, state: _LinkState, event: Event
) -> None:
    vector = await _embed_event(ctx, state, event)
    match = state.candidates.nearest(vector)

    if match is None:
        await _create_thread_for(ctx, state, event, vector)

        return

    await _attach(ctx, state, event, state.threads[match], continuation=True)


async def link_events(
    ctx: StageContext, event_ids: Sequence[str], *, zone: tzinfo
) -> int:
    """An event already in a thread only refreshes that thread's day count; the rest
    join the most similar active thread or start a new one (FR4.1). Returns the number
    of events linked."""

    events = await _load_events(ctx, event_ids)
    state = _LinkState(zone)

    state.threads = await ctx.threads.find_many(
        sorted({event.thread_id for event in events if event.thread_id is not None})
    )

    unlinked: list[Event] = []

    for event in events:
        if event.thread_id is None:
            unlinked.append(event)

            continue

        thread = await _load_thread(ctx, state, event.thread_id)

        if thread is None:
            logger.warning(
                "Event refers to a missing thread; relinking it.",
                extra={"event_id": event.id, "thread_id": event.thread_id},
            )

            unlinked.append(event)

            continue

        await _attach(ctx, state, event, thread, continuation=True)

    if len(unlinked) > 0:
        state.vectors = await ctx.events.centroid_vectors([e.id for e in unlinked])
        await _load_active_candidates(ctx, state)

    for event in unlinked:
        await _link_by_similarity(ctx, state, event)

    logger.info(
        "Linked events to threads.",
        extra={
            "events": len(events),
            "linked": state.linked,
            "continuations": state.continuations,
        },
    )

    return state.linked
