"""Properties for the helpers every repository stores values with.

Timestamps are compared as text in SQL (`WHERE published_at >= ?`), which is correct
only if text order equals time order for every pair of instants. That is a claim over
all pairs, so it is tested as a property with timestamps in any time zone, next to
the round trips for timestamps and JSON.
"""

from datetime import UTC
from datetime import datetime
from datetime import timedelta
from datetime import timezone

import pytest
from hypothesis import example
from hypothesis import given
from hypothesis import strategies as st

from app.repositories._common import QUERY_CHUNK
from app.repositories._common import StoreError
from app.repositories._common import chunks
from app.repositories._common import from_iso
from app.repositories._common import from_json
from app.repositories._common import id_lists
from app.repositories._common import placeholders
from app.repositories._common import to_iso
from app.repositories._common import to_json

# One day inside each end of the calendar, so a shift to UTC stays in range; the ends
# themselves are covered by the F1 tests in tests/unit/sources/test_normalise.py.
moments = st.datetimes(
    min_value=datetime(1, 1, 2),
    max_value=datetime(9999, 12, 30),
    timezones=st.timezones() | st.just(UTC),
)
json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text() | st.floats(allow_nan=False),
    lambda inner: (
        st.lists(inner, max_size=4) | st.dictionaries(st.text(), inner, max_size=4)
    ),
    max_leaves=10,
)


class TestToIso:
    @pytest.mark.parametrize(
        ("moment", "text"),
        [
            (datetime(2026, 11, 2, 9, 0, tzinfo=UTC), "2026-11-02T09:00:00.000000Z"),
            (
                datetime(2026, 11, 2, 17, 0, 0, 5, tzinfo=timezone(timedelta(hours=8))),
                "2026-11-02T09:00:00.000005Z",
            ),
            (
                datetime(2026, 11, 1, 23, 30, tzinfo=timezone(timedelta(hours=-5))),
                "2026-11-02T04:30:00.000000Z",
            ),
            (datetime(999, 1, 1, tzinfo=UTC), "0999-01-01T00:00:00.000000Z"),
            (datetime(1, 1, 1, tzinfo=UTC), "0001-01-01T00:00:00.000000Z"),
            (
                datetime(9999, 12, 31, 23, 59, 59, 999_999, tzinfo=UTC),
                "9999-12-31T23:59:59.999999Z",
            ),
        ],
    )
    def test_examples(self, moment: datetime, text: str) -> None:
        assert to_iso(moment) == text

    @given(first=moments, second=moments)
    @example(
        first=datetime(2026, 3, 29, 0, 30, tzinfo=timezone(timedelta(hours=-14))),
        second=datetime(2026, 3, 29, 23, 30, tzinfo=timezone(timedelta(hours=14))),
    )
    @example(
        first=datetime(999, 12, 31, tzinfo=UTC), second=datetime(1000, 1, 1, tzinfo=UTC)
    )
    def test_text_order_is_time_order(self, first: datetime, second: datetime) -> None:
        # Compared in UTC: Python never calls a local time inside a repeated hour
        # equal to a time in another zone, whatever instant it names.
        earlier, later = first.astimezone(UTC), second.astimezone(UTC)

        assert (to_iso(first) < to_iso(second)) == (earlier < later)
        assert (to_iso(first) == to_iso(second)) == (earlier == later)

    @given(moment=moments)
    def test_the_text_has_a_fixed_width_and_names_utc(self, moment: datetime) -> None:
        text = to_iso(moment)

        assert len(text) == 27
        assert text.endswith("Z")
        assert text[10] == "T"

    @given(moment=moments)
    def test_a_stored_timestamp_reads_back_as_the_same_instant_in_utc(
        self, moment: datetime
    ) -> None:
        read = from_iso(to_iso(moment))

        assert read == moment.astimezone(UTC)
        assert read.utcoffset() == timedelta(0)

    def test_from_iso_accepts_the_database_value_as_any_object(self) -> None:
        class Cell:
            def __str__(self) -> str:
                return "2026-11-02T09:00:00.000000Z"

        assert from_iso(Cell()) == datetime(2026, 11, 2, 9, 0, tzinfo=UTC)


class TestJson:
    @given(value=json_values)
    def test_a_value_reads_back_unchanged(self, value: object) -> None:
        assert from_json(to_json(value)) == value

    def test_the_text_is_compact_and_keeps_characters_outside_ascii(self) -> None:
        assert to_json({"名": ["a", 1], "b": None}) == '{"名":["a",1],"b":null}'

    def test_from_json_accepts_bytes_like_cells_through_str(self) -> None:
        assert from_json('["a"]') == ["a"]


class TestPlaceholders:
    @pytest.mark.parametrize(
        ("count", "text"), [(0, ""), (1, "?"), (2, "?,?"), (5, "?,?,?,?,?")]
    )
    def test_examples(self, count: int, text: str) -> None:
        assert placeholders(count) == text

    @given(count=st.integers(1, 600))
    def test_one_mark_per_value(self, count: int) -> None:
        assert placeholders(count).split(",") == ["?"] * count


def test_store_errors_name_their_service() -> None:
    assert {error.service() for error in StoreError} == {"store"}
    assert StoreError.NOT_FOUND == "not_found"
    assert StoreError.CONFLICT == "conflict"


class TestChunks:
    """Mutation analysis of the change that added `chunks` left one mutant
    alive: a step of 1, which asks for every window of 500 ids in turn. Every caller
    gets the same answer from it, a thousand times slower, so only a test of the
    pieces themselves can tell."""

    @pytest.mark.parametrize("count", [0, 1, QUERY_CHUNK - 1, QUERY_CHUNK])
    def test_up_to_one_chunk_of_values_is_one_piece(self, count: int) -> None:
        values = list(range(count))

        assert list(chunks(values)) == ([values] if count > 0 else [])

    def test_more_values_are_cut_into_pieces_that_do_not_overlap(self) -> None:
        values = list(range(2 * QUERY_CHUNK + 1))

        assert [list(piece) for piece in chunks(values)] == [
            values[:QUERY_CHUNK],
            values[QUERY_CHUNK : 2 * QUERY_CHUNK],
            values[2 * QUERY_CHUNK :],
        ]

    @given(count=st.integers(0, 4 * QUERY_CHUNK))
    def test_the_pieces_put_together_are_the_values(self, count: int) -> None:
        values = list(range(count))
        pieces = list(chunks(values))

        assert [value for piece in pieces for value in piece] == values
        assert all(0 < len(piece) <= QUERY_CHUNK for piece in pieces)


class TestIdLists:
    @given(count=st.integers(0, 2 * QUERY_CHUNK + 1))
    def test_every_id_is_asked_for_in_lists_of_a_few_lengths(self, count: int) -> None:
        ids = [f"id-{number}" for number in range(count)]

        lists = list(id_lists(ids))

        assert list(dict.fromkeys(id_ for each in lists for id_ in each)) == ids
        assert {len(each) for each in lists} <= {1, 10, 50, QUERY_CHUNK}

    def test_a_list_is_filled_up_with_its_last_id(self) -> None:
        assert list(id_lists(["a", "b"])) == [("a", *["b"] * 9)]
