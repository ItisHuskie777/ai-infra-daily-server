"""The reads that answer for many events or threads at once."""

import numpy

from app.adapters.database import ImplementsDatabase
from app.repositories.events import EventRepository
from app.repositories.items import ItemRepository
from app.repositories.threads import ThreadRepository
from app.timestamps import from_iso
from tests.fakes import rows
from tests.fakes.rows import ago

# More than one statement can name.
_MANY = 2_500


def _vector(value: float) -> bytes:
    return numpy.array([value], dtype="<f4").tobytes()


async def _sources(store: ImplementsDatabase) -> None:
    await rows.add(store, "sources", id="alpha")
    await rows.add(store, "sources", id="beta")
    await rows.add(store, "sources", id="gamma")


async def test_events_and_threads_are_found_past_the_limit_of_one_statement(
    store: ImplementsDatabase,
) -> None:
    ids = [f"id-{number}" for number in range(_MANY)]

    await store.execute_many(
        "INSERT INTO threads (id, title, first_seen_at, last_seen_at) "
        "VALUES (?, 'T', app_now(), app_now())",
        [(id_,) for id_ in ids],
    )

    await store.execute_many(
        "INSERT INTO events (id, thread_id, title, created_at, updated_at) "
        "VALUES (?, ?, 'E', app_now(), app_now())",
        [(id_, id_) for id_ in ids],
    )

    events = EventRepository(store, ItemRepository(store))

    found = await events.find_many([*ids, "nobody"])

    assert found.keys() == set(ids)
    assert found["id-7"].thread_id == "id-7"
    assert (await ThreadRepository(store).find_many([*ids, "none"])).keys() == set(ids)
    assert await events.find_many([]) == {}


async def test_a_thread_stands_where_its_newest_event_does(
    store: ImplementsDatabase,
) -> None:
    await _sources(store)

    for name, seen in (("live", 1), ("ended", 30), ("bare", 1)):
        await rows.add(store, "threads", id=name, at=ago(days=seen))

    for name, thread, updated, value in (
        ("old", "live", 3, 0.25),
        ("new", "live", 1, 0.5),
        ("past", "ended", 30, 0.75),
        ("blank", "bare", 1, None),
    ):
        await rows.add(
            store,
            "items",
            id=name,
            embedding=None if value is None else _vector(value),
        )

        await rows.add(
            store,
            "events",
            id=name,
            thread_id=thread,
            centroid_item_id=name,
            updated_at=ago(days=updated),
        )

    found = await EventRepository(store, ItemRepository(store)).latest_thread_vectors(
        seen_since=from_iso(ago(days=7))
    )

    assert {name: vector.tolist() for name, vector in found.items()} == {"live": [0.5]}


async def test_what_was_told_has_its_sources_and_the_time_of_its_reports(
    store: ImplementsDatabase,
) -> None:
    await _sources(store)
    first, last, talked = ago(days=3), ago(days=2), ago(days=1)

    for name, told in (("lately", 1), ("long-ago", 9)):
        await rows.add(store, "events", id=name, centroid_item_id=f"{name}-a")

        await rows.add(
            store, "event_summaries", event_id=name, signature="s", at=ago(days=told)
        )

        for item, source, kind, at in (
            ("a", "alpha", "media", first),
            ("b", "alpha", "primary", last),
            ("c", "beta", "discussion", talked),
            # The source says it again at the same address.
            ("a", "alpha", "media", talked),
        ):
            await rows.add(
                store,
                "items",
                id=f"{name}-{item}{'-again' if (item, at) == ('a', talked) else ''}",
                event_id=name,
                source_id=source,
                kind=kind,
                published_at=at,
                first_seen_at=at,
                embedding=_vector(0.5),
                canonical_url=f"https://{source}.example.org/{item}",
            )

        # Names the address of a report, so it is no other source of the story.
        await rows.add(
            store,
            "items",
            id=f"{name}-d",
            event_id=name,
            source_id="gamma",
            kind="discussion",
            published_at=talked,
            canonical_url="https://alpha.example.org/b",
        )

    (told_event,) = await EventRepository(store, ItemRepository(store)).told_since(
        from_iso(ago(days=7))
    )

    assert told_event.event_id == "lately"
    assert told_event.vector.tolist() == [0.5]
    assert told_event.source_ids == {"alpha", "beta"}

    # When each was first seen, and whether the owner of the news says it.
    assert {report[1:] for report in told_event.reports} == {
        (from_iso(first), from_iso(first), False),
        (from_iso(last), from_iso(last), True),
    }
