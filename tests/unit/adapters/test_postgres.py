"""The parts of the PostgreSQL adapter that need no server."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.adapters import postgres
from app.adapters.database import SQLITE

_OPAQUE = st.sampled_from(
    [
        "'?'",
        "'it''s ?'",
        '"odd?name"',
        "-- why?\n",
        "/* a ? and\n a ' */",
        "$$ ? ' $$",
        "$tag$ ? $$ ? $tag$",
        " a = ",
        ", ",
        "''",
    ]
)


class TestTranslate:
    @pytest.mark.parametrize(
        ("sql", "translated"),
        [
            ("SELECT 1", "SELECT 1"),
            ("VALUES (?,?)", "VALUES ($1,$2)"),
            ("a = ? AND b = '?' AND c = ?", "a = $1 AND b = '?' AND c = $2"),
            ("a = '' AND b = ? AND c = ''", "a = '' AND b = $1 AND c = ''"),
            ("a -- it's\n = ?", "a -- it's\n = $1"),
        ],
    )
    def test_examples(self, sql: str, translated: str) -> None:
        assert postgres.translate(sql) == translated

    @given(pieces=st.lists(st.just("?") | _OPAQUE))
    def test_only_the_placeholders_are_numbered_and_in_order(
        self, pieces: list[str]
    ) -> None:
        # A space keeps two literals side by side from being one with a quote in it.
        count = 0
        expected: list[str] = []

        for piece in pieces:
            count += piece == "?"
            expected.append(f"${count}" if piece == "?" else piece)

        assert postgres.translate(" ".join(pieces)) == " ".join(expected)


class TestValues:
    def test_the_character_nul_is_taken_out_of_text_and_left_in_bytes(self) -> None:
        assert postgres._bindable(("a\x00b", b"a\x00b", 1, None)) == (
            "ab",
            b"a\x00b",
            1,
            None,
        )

    @pytest.mark.parametrize(
        ("status", "rows"),
        [("UPDATE 3", 3), ("INSERT 0 12", 12), ("DELETE 0", 0), ("CREATE TABLE", 0)],
    )
    def test_the_count_comes_from_the_status(self, status: str, rows: int) -> None:
        assert postgres._changed_rows(status) == rows

    @pytest.mark.parametrize(("text", "number"), [("12", 12), ("1.5", 1.5)])
    def test_a_numeric_is_a_number(self, text: str, number: float) -> None:
        found = postgres._to_number(text)

        assert found == number
        assert type(found) is type(number)


class TestClaim:
    def test_only_postgres_locks_the_rows_it_picks(self) -> None:
        def claim(dialect: postgres.Dialect) -> str:
            return dialect.claim(
                table="t",
                where="a = ?",
                order_by="b",
                assignments="c = ?",
                returning="id",
            )

        lock = "LIMIT ? FOR UPDATE SKIP LOCKED) UPDATE t"

        assert lock in claim(postgres.POSTGRES)

        assert claim(SQLITE) == claim(postgres.POSTGRES).replace(
            "FOR UPDATE SKIP LOCKED", ""
        )
