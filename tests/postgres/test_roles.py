"""The rights of the database roles (decision D9). A connection takes the role when it
starts, which gives it the rights a login of that role would have."""

from collections.abc import AsyncGenerator
from collections.abc import Callable

import asyncpg
import pytest

from app.adapters.postgres import PostgresDatabase
from tests.fakes import stores

pytestmark = pytest.mark.postgres

_CONTENT_WRITES = {
    "edition_entries",
    "edition_pairs",
    "editions",
    "event_summaries",
    "events",
    "items",
    "leases",
    "llm_usage",
    "pool_reviews",
    "runs",
    "source_runs",
    "sources",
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

        assert readable == _CONTENT_WRITES | {
            "system_flags",
            "pool_keywords",
            "withdrawn_events",
            "schema_migrations",
        }

        for right in ("INSERT", "UPDATE", "DELETE"):
            assert await _tables(database, "aid_content", right) == _CONTENT_WRITES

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
        "login_tokens",
        "outbox",
        "reactions",
        "sessions",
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
            "SELECT id FROM audit_log",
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


class TestAppRole:
    async def test_it_adds_to_the_audit_log_and_cannot_change_it(
        self, as_role: As
    ) -> None:
        app = as_role("aid_app")

        await app.execute(
            "INSERT INTO audit_log (id, actor, action, created_at) "
            "VALUES ('1', 'ann', 'pause', app_now())"
        )

        for statement in ("UPDATE audit_log SET actor = 'x'", "DELETE FROM audit_log"):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await app.execute(statement)

        assert await app.fetch_all("SELECT actor FROM audit_log") == [{"actor": "ann"}]

    async def test_it_writes_every_other_table_and_defines_none(
        self, database: PostgresDatabase, as_role: As
    ) -> None:
        every = await _tables(database, "postgres", "SELECT")
        written = await _tables(database, "aid_app", "DELETE")

        assert every - written == {"audit_log", "pool_reviews", "schema_migrations"}

        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await as_role("aid_app").execute("CREATE TABLE mine (v TEXT)")


class TestMaintainRole:
    async def test_it_purges_the_audit_log_and_leaves_suppressions(
        self, database: PostgresDatabase
    ) -> None:
        deletes = await _tables(database, "aid_maintain", "DELETE")

        assert "audit_log" in deletes
        assert not {"suppressions", "sources", "system_flags", "leases"} & deletes
        assert "audit_log" not in await _tables(database, "aid_maintain", "UPDATE")

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT email FROM users",
            "UPDATE users SET status = 'active'",
            "SELECT payload_json FROM outbox",
            "UPDATE deliveries SET state = 'queued'",
            "SELECT email_hmac FROM suppressions",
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
