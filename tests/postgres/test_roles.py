"""The rights of the database roles (decision D9). A connection takes the role when it
starts, which gives it the rights a login of that role would have."""

from collections.abc import AsyncGenerator
from collections.abc import Callable
from datetime import timedelta

import asyncpg
import pytest

from app.adapters.postgres import PostgresDatabase
from app.repositories.editions import EditionDraft
from app.repositories.editions import EditionRepository
from tests.fakes import stores

pytestmark = pytest.mark.postgres

_CONTENT_ADDS = {
    "event_summaries",
    "events",
    "items",
    "leases",
    "llm_usage",
    "pool_reviews",
    "runs",
    "source_runs",
    "sources",
    "story_verdicts",
    "threads",
}

type As = Callable[[str], PostgresDatabase]


@pytest.fixture
async def as_role(postgres_url: str) -> AsyncGenerator[As]:
    opened: list[PostgresDatabase] = []
    name = postgres_url.rpartition("/")[2]

    def connect(role: str) -> PostgresDatabase:
        database = PostgresDatabase(stores.address_of(postgres_url, name, role=role))
        opened.append(database)

        return database

    yield connect

    for database in opened:
        await database.close()


async def _tables(database: PostgresDatabase, role: str, right: str) -> set[object]:
    rows = await database.fetch_all(
        "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace "
        "AND relkind = 'r' AND has_table_privilege(?, oid, ?)",
        (role, right),
    )

    return {row["relname"] for row in rows}


class TestContentRole:
    async def test_it_cannot_read_users(self, as_role: As) -> None:
        content = as_role("aid_content")

        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await content.fetch_all("SELECT id FROM users")

        assert await content.fetch_all("SELECT id FROM sources") == []

    async def test_its_rights_are_those_of_the_design_and_no_more(
        self, database: PostgresDatabase
    ) -> None:
        readable = await _tables(database, "aid_content", "SELECT")

        assert readable == _CONTENT_ADDS | {
            "edition_entries",
            "edition_pairs",
            "edition_rules",
            "editions",
            "system_flags",
            "pool_keywords",
            "withdrawn_events",
            "schema_migrations",
        }

        assert await _tables(database, "aid_content", "INSERT") == _CONTENT_ADDS

        for right in ("UPDATE", "DELETE", "TRUNCATE"):
            assert await _tables(database, "aid_content", right) == set()

    @pytest.mark.parametrize(
        "sql",
        [
            "UPDATE editions SET state = 'published'",
            "UPDATE editions SET released_at = app_now()",
            "UPDATE edition_entries SET view_json = '{}'",
            "UPDATE edition_entries SET unpublished = 0",
            "INSERT INTO editions (id, run_id, state, created_at) "
            "VALUES ('x', 'r', 'published', app_now())",
            "INSERT INTO edition_entries SELECT * FROM edition_entries",
            "INSERT INTO edition_pairs VALUES ('live', 'a', 'b', 'repeat')",
            "DELETE FROM editions",
            "DELETE FROM edition_entries",
            "UPDATE edition_rules SET min_hold_seconds = 0",
            "UPDATE system_flags SET value = 0",
            "DELETE FROM withdrawn_events",
            # The choices of readers hang on a source, a withdrawal on an event.
            "DELETE FROM sources",
            "UPDATE sources SET enabled = 1",
            "UPDATE sources SET weight = 9",
            "UPDATE sources SET id = 'other'",
            "DELETE FROM events",
            "UPDATE events SET id = 'other'",
            "DELETE FROM items",
            "UPDATE items SET url = 'https://evil.example'",
            "UPDATE event_summaries SET summary = 'x'",
            "DELETE FROM event_summaries",
        ],
    )
    async def test_it_changes_nothing_that_was_published_or_that_others_rely_on(
        self, sql: str, as_role: As
    ) -> None:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await as_role("aid_content").execute(sql)

    async def test_it_can_store_a_source_run(self, as_role: As) -> None:
        """The number of the row comes from a sequence, which needs no right."""

        content = as_role("aid_content")

        await content.execute(
            "INSERT INTO sources (id, name, kind, category, language, config_json, "
            "created_at, updated_at) "
            "VALUES ('s', 'S', 'rss', 'media', 'en', '{}', app_now(), app_now())"
        )

        stored = await content.execute(
            "INSERT INTO source_runs (source_id, started_at, finished_at, ok) "
            "VALUES ('s', app_now(), app_now(), 1)"
        )

        assert stored == 1


# What the statements of `aid serve` do. `tests/web` runs every page as this role, so a
# right that is missing here is noticed there.
_API_RIGHTS = {
    "SELECT": {
        "consents",
        "deliveries",
        "email_events",
        "event_summaries",
        "identities",
        "login_tokens",
        "rate_limits",
        "reactions",
        "schema_migrations",
        "sessions",
        "suppressions",
        "system_flags",
        "user_sources",
        "users",
    },
    "INSERT": {
        "audit_log",
        "consents",
        "email_events",
        "identities",
        "login_tokens",
        "outbox",
        "rate_limits",
        "reactions",
        "sessions",
        "suppressions",
        "system_flags",
        "user_sources",
        "users",
    },
    "UPDATE": {
        "login_tokens",
        "rate_limits",
        "sessions",
        "suppressions",
        "system_flags",
        "user_sources",
        "users",
    },
    "DELETE": {
        "consents",
        "deliveries",
        "email_events",
        "identities",
        "login_tokens",
        "outbox",
        "reactions",
        "sessions",
        "suppressions",
        "user_sources",
    },
}


class TestApiRole:
    async def test_its_rights_are_those_of_its_statements_and_no_more(
        self, database: PostgresDatabase
    ) -> None:
        for right, tables in _API_RIGHTS.items():
            assert await _tables(database, "aid_api", right) == tables, right

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT payload_json FROM outbox",
            "SELECT config_json FROM sources",
            "UPDATE sources SET enabled = 1",
            "UPDATE deliveries SET placements_json = '[]'",
            "SELECT id FROM editions",
            "UPDATE editions SET state = 'published'",
            "UPDATE edition_entries SET unpublished = 0",
            "DELETE FROM users",
            "SELECT actor FROM audit_log",
            "CREATE TABLE mine (v TEXT)",
        ],
    )
    async def test_what_a_stranger_who_took_it_over_cannot_do(
        self, sql: str, as_role: As
    ) -> None:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await as_role("aid_api").execute(sql)


class TestReadonlyRole:
    async def test_it_changes_nothing(self, database: PostgresDatabase) -> None:
        for right in ("INSERT", "UPDATE", "DELETE"):
            assert await _tables(database, "aid_readonly", right) == set()

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT email FROM users",
            "SELECT interests_json FROM users",
            "SELECT email FROM outbox",
            "SELECT payload FROM send_batches",
            "SELECT email_hmac FROM suppressions",
            "SELECT token_hash FROM sessions",
            "SELECT ip FROM consents",
            "SELECT config_json FROM sources",
            "SELECT detail_json FROM audit_log",
        ],
    )
    async def test_it_sees_no_address_and_no_secret(
        self, sql: str, as_role: As
    ) -> None:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await as_role("aid_readonly").fetch_all(sql)


_DRAFT = EditionDraft(id="new", run_id="r", entries=(), pairs=(), stats={})


async def _state(database: PostgresDatabase, edition_id: str) -> object:
    row = await database.fetch_one(
        "SELECT state FROM editions WHERE id = ?", (edition_id,)
    )

    return None if row is None else row["state"]


class TestPublishing:
    """Everything below is asked for with the rights of the content run."""

    @pytest.fixture
    async def content(self, as_role: As) -> PostgresDatabase:
        """With one draft, `new`."""

        content = as_role("aid_content")
        await EditionRepository(content).save_draft(_DRAFT)

        return content

    @pytest.mark.parametrize(
        ("asked", "held"),
        [(0, 600), (-9e9, 600), (1800, 1800), (7200, 7200), (9e9, 86_400)],
    )
    async def test_the_hold_is_never_shorter_than_the_rule_nor_longer_than_a_day(
        self, asked: float, held: int, content: PostgresDatabase
    ) -> None:
        published = await EditionRepository(content).publish(
            "new", hold=timedelta(seconds=asked)
        )

        row = await content.fetch_one(
            "SELECT extract(epoch FROM released_at::timestamptz "
            "- published_at::timestamptz)::int AS held FROM editions"
        )

        assert published
        assert row == {"held": held}

    async def test_a_hold_that_is_no_number_ends_too(
        self, content: PostgresDatabase
    ) -> None:
        assert await content.fetch_one("SELECT publish_edition('new', 'NaN') AS done")

        assert await content.fetch_all(
            "SELECT id FROM editions WHERE released_at < app_now_plus(86401)"
        ) == [{"id": "new"}]

    async def test_an_operator_sets_the_rule(
        self, as_role: As, content: PostgresDatabase
    ) -> None:
        await as_role("aid_operator").execute(
            "UPDATE edition_rules SET min_hold_seconds = 0"
        )

        await EditionRepository(content).publish("new", hold=timedelta())

        assert await content.fetch_all(
            "SELECT id FROM editions WHERE released_at = published_at"
        ) == [{"id": "new"}]

    async def test_nothing_is_published_while_publishing_is_paused(
        self, database: PostgresDatabase, content: PostgresDatabase
    ) -> None:
        await database.execute(
            "INSERT INTO system_flags (name, value, updated_at, updated_by) "
            "VALUES ('publish_paused', 1, app_now(), 'ann') "
            "ON CONFLICT (name) DO UPDATE SET value = 1"
        )

        assert not await EditionRepository(content).publish("new", hold=timedelta())
        assert await _state(content, "new") == "draft"

    @pytest.mark.parametrize("state", ["gated", "held", "published", "revoked"])
    async def test_only_a_draft_is_published_refused_or_deleted(
        self, state: str, database: PostgresDatabase, content: PostgresDatabase
    ) -> None:
        await database.execute("UPDATE editions SET state = ?", (state,))
        editions = EditionRepository(content)

        assert not await editions.publish("new", hold=timedelta())
        await editions.refuse("new")
        assert await editions.delete_drafts() == 0
        assert await _state(content, "new") == state

    async def test_a_draft_does_not_take_the_place_of_an_edition(
        self, content: PostgresDatabase
    ) -> None:
        editions = EditionRepository(content)
        await editions.publish("new", hold=timedelta())

        with pytest.raises(asyncpg.UniqueViolationError):
            await editions.save_draft(_DRAFT)

        assert await _state(content, "new") == "published"

    async def test_a_table_of_its_own_does_not_stand_in_for_a_real_one(
        self, database: PostgresDatabase, content: PostgresDatabase
    ) -> None:
        """The functions run with the rights of the migrator, so what they name must
        not be for the caller to choose."""

        async with content.atomic():
            await content.execute(
                "CREATE TEMP TABLE edition_rules AS SELECT 0 AS min_hold_seconds"
            )

            await EditionRepository(content).publish("new", hold=timedelta())

        row = await database.fetch_one(
            "SELECT released_at > published_at AS is_held FROM editions"
        )

        assert row == {"is_held": True}

    async def test_a_function_with_the_rights_of_the_migrator_names_its_schemas(
        self, database: PostgresDatabase
    ) -> None:
        rows = await database.fetch_all(
            "SELECT proname, array_to_string(proconfig, ';') AS config, "
            "has_function_privilege('public', oid, 'EXECUTE') AS is_open "
            "FROM pg_proc WHERE prosecdef "
            "AND pronamespace = 'public'::regnamespace ORDER BY proname"
        )

        assert [row["proname"] for row in rows] == [
            "delete_drafts",
            "publish_edition",
            "refuse_edition",
            "write_draft",
        ]

        assert {(row["config"], row["is_open"]) for row in rows} == {
            ("search_path=pg_catalog, public, pg_temp", False)
        }

    async def test_operators_alone_change_the_rule(
        self, database: PostgresDatabase
    ) -> None:
        writers = await database.fetch_all(
            "SELECT DISTINCT rolname, right_name FROM pg_roles, "
            "unnest(ARRAY['INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']) AS right_name "
            "WHERE rolname LIKE 'aid\\_%' "
            "AND has_table_privilege(rolname, 'edition_rules', right_name)"
        )

        assert writers == []

        changers = await database.fetch_all(
            "SELECT rolname FROM pg_roles WHERE rolname LIKE 'aid\\_%' "
            "AND has_any_column_privilege(rolname, 'edition_rules', 'UPDATE')"
        )

        assert changers == [{"rolname": "aid_operator"}]

    @pytest.mark.parametrize(
        "role",
        [
            "aid_api",
            "aid_app",
            "aid_operator",
            "aid_maintain",
            "aid_readonly",
            "aid_departures",
        ],
    )
    async def test_no_other_role_calls_the_functions(
        self, role: str, as_role: As
    ) -> None:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await as_role(role).fetch_all("SELECT publish_edition('new', 0)")


# `tests/integration/delivery` runs the workers as this role.
_WORKER_RIGHTS = {
    "SELECT": {
        "deliveries",
        "edition_entries",
        "edition_pairs",
        "edition_rules",
        "editions",
        "email_events",
        "event_summaries",
        "outbox",
        "rate_limits",
        "runs",
        "schema_migrations",
        "send_batches",
        "source_runs",
        "suppressions",
        "system_flags",
        "user_sources",
        "users",
    },
    "INSERT": {"deliveries", "send_batches", "system_flags"},
    "UPDATE": {"deliveries", "outbox", "send_batches", "system_flags"},
    "DELETE": {"outbox"},
}


class TestWorkerRole:
    async def test_its_rights_are_those_of_its_statements_and_no_more(
        self, database: PostgresDatabase
    ) -> None:
        for right, tables in _WORKER_RIGHTS.items():
            assert await _tables(database, "aid_app", right) == tables, right

    @pytest.mark.parametrize(
        "sql",
        [
            "UPDATE users SET status = 'active'",
            "UPDATE users SET email = 'x'",
            "DELETE FROM suppressions",
            "SELECT token_hash FROM sessions",
            "SELECT token_hash FROM login_tokens",
            "UPDATE editions SET state = 'published'",
            "UPDATE editions SET released_at = app_now()",
            "UPDATE edition_entries SET unpublished = 0",
            "UPDATE sources SET enabled = 1",
            "SELECT config_json FROM sources",
            "INSERT INTO audit_log (id, actor, action, created_at) "
            "VALUES ('1', 'ann', 'pause', app_now())",
            "CREATE TABLE mine (v TEXT)",
        ],
    )
    async def test_what_belongs_to_a_reader_or_an_operator_is_not_for_it(
        self, sql: str, as_role: As
    ) -> None:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await as_role("aid_app").execute(sql)


# `tests/web/test_admin.py` and `test_import_legacy.py` run the commands as this role.
_OPERATOR_RIGHTS = {
    "INSERT": {
        "audit_log",
        "leases",
        "login_tokens",
        "outbox",
        "sources",
        "system_flags",
        "user_sources",
        "users",
        "withdrawn_events",
    },
    "UPDATE": {
        "deliveries",
        "leases",
        "sources",
        "system_flags",
        "user_sources",
        "users",
    },
    "DELETE": {
        "consents",
        "deliveries",
        "email_events",
        "identities",
        "login_tokens",
        "outbox",
        "reactions",
        "sessions",
        "suppressions",
        "user_sources",
        "withdrawn_events",
    },
}


class TestOperatorRole:
    async def test_its_rights_are_those_of_the_commands_and_no_more(
        self, database: PostgresDatabase
    ) -> None:
        for right, tables in _OPERATOR_RIGHTS.items():
            assert await _tables(database, "aid_operator", right) == tables, right

    async def test_it_adds_to_the_audit_log_and_cannot_change_it(
        self, as_role: As
    ) -> None:
        operator = as_role("aid_operator")

        await operator.execute(
            "INSERT INTO audit_log (id, actor, action, created_at) "
            "VALUES ('1', 'ann', 'pause', app_now())"
        )

        for statement in ("UPDATE audit_log SET actor = 'x'", "DELETE FROM audit_log"):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await operator.execute(statement)

        assert await operator.fetch_all("SELECT actor FROM audit_log") == [
            {"actor": "ann"}
        ]

    @pytest.mark.parametrize(
        "sql",
        [
            "INSERT INTO editions (id, run_id, state, created_at) "
            "VALUES ('x', 'r', 'published', app_now())",
            "UPDATE editions SET released_at = app_now()",
            "UPDATE edition_entries SET view_json = '{}'",
            "DELETE FROM edition_rules",
            "DELETE FROM sources",
            "CREATE TABLE mine (v TEXT)",
        ],
    )
    async def test_it_writes_no_edition_and_defines_nothing(
        self, sql: str, as_role: As
    ) -> None:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await as_role("aid_operator").execute(sql)


class TestMaintainRole:
    async def test_it_purges_the_audit_log_and_changes_none_of_it(
        self, database: PostgresDatabase
    ) -> None:
        deletes = await _tables(database, "aid_maintain", "DELETE")

        assert "audit_log" in deletes
        assert not {"sources", "system_flags", "leases"} & deletes
        assert "audit_log" not in await _tables(database, "aid_maintain", "UPDATE")

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT email FROM users",
            "UPDATE users SET status = 'active'",
            "SELECT payload_json FROM outbox",
            "UPDATE deliveries SET state = 'queued'",
            "SELECT email_hmac FROM suppressions",
            "UPDATE suppressions SET expires_at = app_now()",
            "UPDATE send_batches SET state = 'sent'",
        ],
    )
    async def test_it_sees_no_address_and_changes_no_state(
        self, sql: str, as_role: As
    ) -> None:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await as_role("aid_maintain").execute(sql)


class TestMigrator:
    async def test_an_owner_without_other_rights_can_migrate(
        self, postgres_server: str, database: PostgresDatabase
    ) -> None:
        """`database` has the roles of the service made already, as the operator does
        for a migrator that may not create any."""

        await database.fetch_all("SELECT 1")
        role, name = stores.new_name(), stores.new_name()
        await stores.run(postgres_server, f"CREATE ROLE {role}")

        await stores.create(
            postgres_server, name, options=f"OWNER {role} TEMPLATE template0"
        )

        migrator = PostgresDatabase(stores.address_of(postgres_server, name, role=role))

        applied = await migrator.migrate(stores.MIGRATIONS / "postgres")

        await migrator.close()
        await stores.drop(postgres_server, name)
        await stores.run(postgres_server, f"DROP ROLE {role}")
        assert applied == ["0001_baseline.sql", "0002_grants.sql"]
