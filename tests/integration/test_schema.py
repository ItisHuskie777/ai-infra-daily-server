"""The 4.0 schema is written twice, once for each engine. The databases themselves are
compared here, so a column added to one file only is a failing test and not a surprise
in production. Constraints that the engines describe differently are compared in the
text of the two files."""

import re
import sqlite3
from collections.abc import AsyncGenerator
from enum import StrEnum
from pathlib import Path

import asyncpg
import pytest

from app.adapters.database import ImplementsDatabase
from app.adapters.database import SqliteDatabase
from app.adapters.postgres import PostgresDatabase
from app.models import DigestSection
from app.models import DigestStyle
from app.models import FeedbackSignal
from app.models import ItemKind
from app.models import Language
from app.models import PairRelation
from app.models import QuizQuestion
from app.models import SourceCategory
from app.repositories import SystemFlag
from tests.fakes import stores

_TABLES = {
    "audit_log",
    "consents",
    "deliveries",
    "edition_entries",
    "edition_pairs",
    "edition_rules",
    "editions",
    "email_events",
    "event_summaries",
    "events",
    "items",
    "leases",
    "llm_usage",
    "identities",
    "login_tokens",
    "outbox",
    "pool_keywords",
    "pool_reviews",
    "rate_limits",
    "reactions",
    "runs",
    "send_batches",
    "sessions",
    "source_runs",
    "sources",
    "story_verdicts",
    "suppressions",
    "system_flags",
    "threads",
    "user_sources",
    "users",
    "withdrawn_events",
}
_USER_OWNED = {
    "identities",
    "login_tokens",
    "outbox",
    "consents",
    "deliveries",
    "email_events",
    "reactions",
    "sessions",
    "user_sources",
}
_SAME_TYPE = {
    "text": "TEXT",
    "integer": "INTEGER",
    "bigint": "INTEGER",
    "double precision": "REAL",
    "bytea": "BLOB",
}

type Column = tuple[str, str, bool]
type Shape = dict[str, list[Column]]


@pytest.fixture
async def sqlite_store(tmp_path: Path) -> AsyncGenerator[ImplementsDatabase]:
    database = SqliteDatabase(str(tmp_path / "schema.sqlite"))
    await stores.migrate(database)

    yield database

    await database.close()


@pytest.fixture
async def postgres_store(postgres_url: str) -> AsyncGenerator[ImplementsDatabase]:
    database = PostgresDatabase(postgres_url)

    yield database

    await database.close()


def _without_record(shape: Shape) -> Shape:
    return {name: found for name, found in shape.items() if name in _TABLES}


async def _sqlite_columns(store: ImplementsDatabase) -> Shape:
    rows = await store.fetch_all(
        'SELECT m.name AS table_name, c.name, c.type, c."notnull" AS required '
        "FROM sqlite_master m, pragma_table_info(m.name) c "
        "WHERE m.type = 'table' AND m.name NOT LIKE 'sqlite_%' ORDER BY m.name, c.cid"
    )

    shape: Shape = {}

    for row in rows:
        shape.setdefault(str(row["table_name"]), []).append(
            (str(row["name"]), str(row["type"]), bool(row["required"]))
        )

    return shape


async def _postgres_columns(store: ImplementsDatabase) -> Shape:
    rows = await store.fetch_all(
        "SELECT table_name, column_name, data_type, is_nullable "
        "FROM information_schema.columns WHERE table_schema = 'public' "
        "ORDER BY table_name, ordinal_position"
    )

    shape: Shape = {}

    for row in rows:
        if str(row["table_name"]) in _TABLES:
            shape.setdefault(str(row["table_name"]), []).append(
                (
                    str(row["column_name"]),
                    _SAME_TYPE[str(row["data_type"])],
                    row["is_nullable"] == "NO",
                )
            )

    return shape


async def _sqlite_unique_keys(store: ImplementsDatabase) -> set[tuple[str, str]]:
    """The columns of every key; an expression in one is written as `*`."""

    rows = await store.fetch_all(
        "SELECT m.name AS table_name, (SELECT GROUP_CONCAT(COALESCE(x.name, '*'), ',' "
        "ORDER BY x.seqno) FROM pragma_index_info(i.name) x) AS columns "
        "FROM sqlite_master m, pragma_index_list(m.name) i "
        "WHERE m.type = 'table' AND i.\"unique\" = 1"
    )

    return {(str(row["table_name"]), str(row["columns"])) for row in rows}


async def _postgres_unique_keys(store: ImplementsDatabase) -> set[tuple[str, str]]:
    rows = await store.fetch_all(
        "SELECT t.relname AS table_name, (SELECT string_agg(COALESCE(a.attname, '*'), "
        "',' ORDER BY k.position) FROM unnest(i.indkey) WITH ORDINALITY "
        "AS k (number, position) LEFT JOIN pg_attribute a "
        "ON a.attrelid = i.indrelid AND a.attnum = k.number AND k.number > 0) "
        "AS columns FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid "
        "WHERE i.indisunique AND t.relnamespace = 'public'::regnamespace"
    )

    return {(str(row["table_name"]), str(row["columns"])) for row in rows}


async def _sqlite_references(store: ImplementsDatabase) -> set[tuple[str, ...]]:
    rows = await store.fetch_all(
        'SELECT m.name AS owner, f."from" AS name, f."table" AS target, '
        "f.on_delete AS action FROM sqlite_master m, pragma_foreign_key_list(m.name) f "
        "WHERE m.type = 'table'"
    )

    return {tuple(str(value) for value in row.values()) for row in rows}


async def _postgres_references(store: ImplementsDatabase) -> set[tuple[str, ...]]:
    rows = await store.fetch_all(
        "SELECT c.conrelid::regclass::text AS owner, a.attname::text AS name, "
        "c.confrelid::regclass::text AS target, CASE c.confdeltype::text "
        "WHEN 'c' THEN 'CASCADE' WHEN 'a' THEN 'NO ACTION' ELSE '?' END AS action "
        "FROM pg_constraint c JOIN pg_attribute a "
        "ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] WHERE c.contype = 'f'"
    )

    return {tuple(str(value) for value in row.values()) for row in rows}


def _statements(engine: str) -> dict[str, str]:
    """Every CREATE TABLE and CREATE INDEX of a baseline by name, without comments,
    line breaks and the collation, which only one engine names."""

    text = (stores.MIGRATIONS / engine / "0001_baseline.sql").read_text("utf-8")
    text = re.sub(r"--[^\n]*", "", text).replace(' COLLATE "C"', "")
    flat = re.sub(r"\s+", " ", text)

    return {
        found["name"]: found["body"]
        for found in re.finditer(
            r"CREATE (?:UNIQUE )?(?:TABLE|INDEX) (?P<name>\w+) (?P<body>[^;]+);", flat
        )
    }


def _checks(statement: str) -> list[str]:
    return re.findall(
        r"CHECK \((\w+ (?:IN \([^)]*\)|BETWEEN \d+ AND \d+))\)", statement
    )


def _allowed(table: str, column: str) -> set[str]:
    for check in _checks(_statements("postgres")[table]):
        name, _, values = check.partition(" IN ")

        if name == column:
            return set(re.findall(r"'([^']*)'", values))

    return set()


@pytest.mark.postgres
class TestTheTwoSchemas:
    async def test_the_tables_and_columns_are_the_same(
        self, sqlite_store: ImplementsDatabase, postgres_store: ImplementsDatabase
    ) -> None:
        on_sqlite = await _sqlite_columns(sqlite_store)
        on_postgres = await _postgres_columns(postgres_store)

        assert set(on_sqlite) == _TABLES | {"schema_migrations"}
        assert _without_record(on_sqlite) == on_postgres

    async def test_the_unique_keys_are_the_same(
        self, sqlite_store: ImplementsDatabase, postgres_store: ImplementsDatabase
    ) -> None:
        on_sqlite = await _sqlite_unique_keys(sqlite_store)
        on_postgres = await _postgres_unique_keys(postgres_store)

        # SQLite keeps an INTEGER PRIMARY KEY in the table and has no index for it.
        assert on_sqlite | {("source_runs", "id")} == on_postgres
        assert ("deliveries", "user_id,local_date") in on_postgres
        assert ("reactions", "user_id,delivery_id,kind,*,*,*,*") in on_postgres

    async def test_the_foreign_keys_are_the_same(
        self, sqlite_store: ImplementsDatabase, postgres_store: ImplementsDatabase
    ) -> None:
        on_postgres = await _postgres_references(postgres_store)

        assert await _sqlite_references(sqlite_store) == on_postgres

        assert {
            (owner, action)
            for owner, _, target, action in on_postgres
            if target == "users"
        } == {(owner, "CASCADE") for owner in _USER_OWNED}

        assert "editions" not in {
            target for owner, _, target, _ in on_postgres if owner == "deliveries"
        }

    async def test_every_text_column_has_the_c_collation(
        self, postgres_store: ImplementsDatabase
    ) -> None:
        rows = await postgres_store.fetch_all(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND data_type = 'text' "
            "AND collation_name IS DISTINCT FROM 'C' "
            "AND table_name <> 'schema_migrations'"
        )

        assert rows == []


class TestTheTwoFiles:
    def test_the_same_numbers_exist_for_both_engines(self) -> None:
        names = [
            sorted(path.name for path in (stores.MIGRATIONS / engine).glob("*.sql"))
            for engine in ("sqlite", "postgres")
        ]

        assert names[0] == names[1]

    def test_the_checks_and_the_indexes_are_the_same(self) -> None:
        on_sqlite, on_postgres = _statements("sqlite"), _statements("postgres")
        indexes = set(on_postgres) - _TABLES

        assert set(on_sqlite) == set(on_postgres)

        assert {name: on_sqlite[name] for name in indexes} == {
            name: on_postgres[name] for name in indexes
        }

        assert {name: _checks(on_sqlite[name]) for name in _TABLES} == {
            name: _checks(on_postgres[name]) for name in _TABLES
        }

    @pytest.mark.parametrize(
        ("table", "column", "values"),
        [
            ("sources", "category", SourceCategory),
            ("sources", "language", Language),
            ("items", "kind", ItemKind),
            ("items", "language", Language),
            ("event_summaries", "language", Language),
            ("edition_entries", "section", DigestSection),
            ("edition_pairs", "relation", PairRelation),
            ("users", "digest_style", DigestStyle),
            ("reactions", "signal", FeedbackSignal),
            ("reactions", "question", QuizQuestion),
            ("system_flags", "name", SystemFlag),
        ],
    )
    def test_a_check_allows_exactly_the_values_of_the_enum(
        self, table: str, column: str, values: type[StrEnum]
    ) -> None:
        assert _allowed(table, column) == {str(value) for value in values}


async def _add_user(store: ImplementsDatabase, status: str = "active") -> None:
    await store.execute(
        "INSERT INTO users (id, email, status, timezone, delivery_hour, digest_style, "
        "jitter_slot, created_at, updated_at) "
        "VALUES ('u', 'u@example.org', ?, 'UTC', 8, 'brief', 0, app_now(), app_now())",
        (status,),
    )


async def _add_reaction(store: ImplementsDatabase, id_: str, signal: str) -> int:
    return await store.execute(
        "INSERT INTO reactions (id, user_id, delivery_id, kind, event_id, signal, "
        "created_at) VALUES (?, 'u', 'u:2026-11-02', 'feedback', 'e', ?, app_now()) "
        "ON CONFLICT DO NOTHING",
        (id_, signal),
    )


class TestRules:
    async def test_a_value_outside_an_enumeration_is_refused(
        self, store: ImplementsDatabase
    ) -> None:
        with pytest.raises((sqlite3.IntegrityError, asyncpg.CheckViolationError)):
            await _add_user(store, status="asleep")

    async def test_the_same_reaction_counts_once_whatever_is_missing_from_it(
        self, store: ImplementsDatabase
    ) -> None:
        await _add_user(store)

        first = await _add_reaction(store, "r1", "more_like_this")
        again = await _add_reaction(store, "r2", "more_like_this")
        other = await _add_reaction(store, "r3", "less_like_this")

        assert (first, again, other) == (1, 0, 1)

    async def test_what_a_user_owns_goes_with_the_user(
        self, store: ImplementsDatabase
    ) -> None:
        await _add_user(store)
        await _add_reaction(store, "r1", "more_like_this")

        await store.execute(
            "INSERT INTO deliveries (id, user_id, local_date, state, available_at, "
            "due_at, expires_at, created_at) VALUES ('u:2026-11-02', 'u', "
            "'2026-11-02', 'queued', app_now(), app_now(), app_now(), app_now())"
        )

        await store.execute(
            "INSERT INTO consents (id, user_id, text_version, requested_at) "
            "VALUES ('c', 'u', '1', app_now())"
        )

        assert await store.execute("DELETE FROM users WHERE id = 'u'") == 1
        assert await store.fetch_all("SELECT id FROM reactions") == []
        assert await store.fetch_all("SELECT id FROM deliveries") == []
        assert await store.fetch_all("SELECT id FROM consents") == []
