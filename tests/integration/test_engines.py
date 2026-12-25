"""What the two engines promise in common: the same call has the same outcome on SQLite,
which the other tests run on, and on PostgreSQL, which the service runs on."""

import re
import sqlite3
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import asyncpg
import pytest

from app.adapters.database import ImplementsDatabase
from app.timestamps import from_iso
from app.timestamps import to_iso
from tests.fakes.stores import MIGRATIONS
from tests.fakes.stores import OpenDatabase

_REFUSED = (sqlite3.IntegrityError, asyncpg.IntegrityConstraintViolationError)
_INSERT = "INSERT INTO threads (id, title, first_seen_at, last_seen_at) VALUES "
_AT = "2026-11-02T08:00:00.000000Z"


async def _add(store: ImplementsDatabase, *ids: str) -> None:
    await store.execute_many(
        f"{_INSERT} (?, ?, ?, ?)", [(id_, f"Thread {id_}", _AT, _AT) for id_ in ids]
    )


async def _ids(store: ImplementsDatabase) -> list[object]:
    rows = await store.fetch_all("SELECT id FROM threads ORDER BY id")

    return [row["id"] for row in rows]


class TestStatements:
    async def test_execute_returns_the_number_of_rows_changed(
        self, store: ImplementsDatabase
    ) -> None:
        await _add(store, "a", "b", "c")

        assert (
            await store.execute("UPDATE threads SET day_count = 9 WHERE id > ?", ("a",))
            == 2
        )

        assert await store.execute("DELETE FROM threads WHERE id = 'z'") == 0
        assert await store.execute(f"{_INSERT} ('d', 'D', '{_AT}', '{_AT}')") == 1

    async def test_execute_returning_gives_the_rows_and_keeps_the_write(
        self, store: ImplementsDatabase
    ) -> None:
        await _add(store, "a", "b")

        rows = await store.execute_returning(
            "UPDATE threads SET day_count = day_count + 1 WHERE id = ? "
            "RETURNING id, day_count",
            ("a",),
        )

        assert rows == [{"id": "a", "day_count": 2}]

        assert await store.fetch_one(
            "SELECT day_count FROM threads WHERE id = 'a'"
        ) == {"day_count": 2}

    async def test_a_question_mark_in_a_literal_is_not_a_placeholder(
        self, store: ImplementsDatabase
    ) -> None:
        row = await store.fetch_one(
            "SELECT 'it''s?' AS literal /* why? */ FROM threads WHERE id = ? -- or ?",
            ("a",),
        )

        await _add(store, "a")

        assert row is None

        assert await store.fetch_one(
            "SELECT 'it''s?' AS literal /* why? */ FROM threads WHERE id = ? -- or ?",
            ("a",),
        ) == {"literal": "it's?"}

    async def test_bytes_and_large_numbers_read_back_as_they_were(
        self, store: ImplementsDatabase
    ) -> None:
        payload = bytes(range(256))

        await store.execute(
            "INSERT INTO send_batches (id, state, available_at, payload, created_at) "
            "VALUES ('b', 'pending', app_now(), ?, app_now())",
            (payload,),
        )

        await store.execute_many(
            "INSERT INTO llm_usage (day, tokens) VALUES (?, ?)",
            [("2026-11-01", 2**40), ("2026-11-02", 1)],
        )

        stored = await store.fetch_one("SELECT payload FROM send_batches")
        total = await store.fetch_one("SELECT SUM(tokens) AS total FROM llm_usage")

        assert stored == {"payload": payload}
        assert total == {"total": 2**40 + 1}
        assert total is not None
        assert isinstance(total["total"], int)

    async def test_text_is_ordered_by_code_point(
        self, store: ImplementsDatabase
    ) -> None:
        await _add(store, "b", "B", "a", "Z", "é")

        assert await _ids(store) == ["B", "Z", "a", "b", "é"]


class TestClock:
    async def test_the_clock_has_the_format_of_the_stored_timestamps(
        self, store: ImplementsDatabase
    ) -> None:
        row = await store.fetch_one("SELECT app_now() AS now")
        assert row is not None
        text = str(row["now"])

        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", text)
        assert to_iso(from_iso(text)) == text
        assert abs(from_iso(text) - datetime.now(tz=UTC)) < timedelta(minutes=1)

    @pytest.mark.parametrize("seconds", [90, 0.5, -3600, 0])
    async def test_app_now_plus_adds_seconds_to_one_reading(
        self, store: ImplementsDatabase, seconds: float
    ) -> None:
        before = await store.now()
        row = await store.fetch_one("SELECT app_now_plus(?) AS later", (seconds,))
        after = await store.now()

        assert row is not None
        later = from_iso(row["later"])
        step = timedelta(seconds=seconds)
        assert before + step <= later <= after + step


class TestAtomic:
    async def test_a_block_takes_effect_as_a_whole(
        self, store: ImplementsDatabase
    ) -> None:
        async with store.atomic():
            await _add(store, "a")
            await store.transaction([("DELETE FROM threads WHERE id = ?", ("a",))])

            returned = await store.execute_returning(
                f"{_INSERT} (?, 'B', ?, ?) RETURNING id", ("b", _AT, _AT)
            )

            inside = await _ids(store)

        assert returned == [{"id": "b"}]
        assert inside == ["b"]
        assert await _ids(store) == ["b"]

    async def test_a_block_left_by_an_error_changes_nothing(
        self, store: ImplementsDatabase
    ) -> None:
        with pytest.raises(_REFUSED):
            async with store.atomic():
                await _add(store, "a")
                await _add(store, "a")

        assert await _ids(store) == []
        await _add(store, "next")
        assert await _ids(store) == ["next"]

    async def test_a_batch_or_transaction_with_one_bad_row_stores_nothing(
        self, store: ImplementsDatabase
    ) -> None:
        with pytest.raises(_REFUSED):
            await _add(store, "a", "b", "a")

        with pytest.raises(_REFUSED):
            await store.transaction(
                [(f"{_INSERT} ('c', 'C', '{_AT}', '{_AT}')", ())] * 2
            )

        assert await _ids(store) == []


class TestClaim:
    async def test_a_claim_takes_the_first_rows_that_match(
        self, store: ImplementsDatabase
    ) -> None:
        await _add(store, "a", "b", "c", "d")
        await store.execute("UPDATE threads SET day_count = 9 WHERE id = 'a'")

        statement = store.dialect.claim(
            table="threads",
            where="day_count = ?",
            order_by="id",
            assignments="day_count = 9, title = ?",
            returning="id, title",
        )

        first = await store.execute_returning(statement, (1, 2, "taken"))
        second = await store.execute_returning(statement, (1, 2, "taken"))
        third = await store.execute_returning(statement, (1, 2, "taken"))

        assert sorted(str(row["id"]) for row in first) == ["b", "c"]
        assert second == [{"id": "d", "title": "taken"}]
        assert third == []


class TestMigrate:
    async def test_a_second_run_applies_nothing(
        self, open_store: OpenDatabase, store: ImplementsDatabase
    ) -> None:
        other = open_store()

        assert await store.migrate(MIGRATIONS / store.dialect.name) == []
        assert await other.migrate(MIGRATIONS / other.dialect.name) == []
        await other.close()
