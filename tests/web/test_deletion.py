"""Deletion and export against the schema itself: the tables that hold something of a
user are read from the database, so a new one fails here until the code knows it."""

import pytest

from app import keys
from app.adapters.database import ImplementsDatabase
from app.repositories import account_data
from app.repositories.identities import Identity
from app.repositories.suppressions import SuppressionReason
from app.web import account
from tests.web.site import ANN
from tests.web.site import BOB
from tests.web.site import ORIGIN
from tests.web.site import Site

_POSTGRES_COLUMNS = (
    "SELECT table_name, column_name FROM information_schema.columns "
    "WHERE table_schema = current_schema()"
)
_SQLITE_COLUMNS = (
    "SELECT m.name AS table_name, c.name AS column_name FROM sqlite_master m, "
    "pragma_table_info(m.name) c WHERE m.type = 'table'"
)
_POSTGRES_POINTERS = (
    "SELECT conrelid::regclass::text AS table_name FROM pg_constraint "
    "WHERE contype = 'f' AND confrelid = 'users'::regclass"
)
_SQLITE_POINTERS = (
    "SELECT m.name AS table_name FROM sqlite_master m, "
    "pragma_foreign_key_list(m.name) k "
    "WHERE m.type = 'table' AND k.\"table\" = 'users'"
)


async def _columns(store: ImplementsDatabase, kind: str) -> set[tuple[str, str]]:
    rows = await store.fetch_all(
        _POSTGRES_COLUMNS if kind == "postgres" else _SQLITE_COLUMNS
    )

    return {(str(row["table_name"]), str(row["column_name"])) for row in rows}


async def _pointing_at_users(store: ImplementsDatabase, kind: str) -> set[str]:
    """Whatever the column is called."""

    rows = await store.fetch_all(
        _POSTGRES_POINTERS if kind == "postgres" else _SQLITE_POINTERS
    )

    return {str(row["table_name"]) for row in rows}


async def _user_tables(store: ImplementsDatabase) -> set[str]:
    kind = "postgres" if "Postgres" in type(store).__name__ else "sqlite"

    named = {
        table
        for table, column in await _columns(store, kind)
        if column == "user_id" or "email" in column or column in {"ip", "address"}
    }

    return (named | await _pointing_at_users(store, kind)) - account_data.KEPT


async def _fill(site: Site) -> str:
    """A row of Ann in every table that can have one."""

    await site.member()
    user_id = await site.user_id()
    delivery_id = await site.add_delivery(user_id)
    await site.add_delivery(user_id, date="2026-12-25", state="queued")
    await site.add_source()
    await site.ctx.user_sources.set_muted(user_id, "alpha", muted=True)

    await site.ctx.identities.add(
        Identity(issuer="https://login.example.org", subject=user_id), user_id=user_id
    )

    await site.store.execute(
        "INSERT INTO reactions (id, user_id, delivery_id, kind, question, answer, "
        "created_at) VALUES ('r', ?, ?, 'quiz', 'length', 'more', app_now())",
        (user_id, delivery_id),
    )

    await site.store.execute(
        "INSERT INTO email_events (id, provider_event_id, user_id, delivery_id, type, "
        "created_at) VALUES ('e', 'p', ?, ?, 'delivered', app_now())",
        (user_id, delivery_id),
    )

    return user_id


async def _delete(site: Site) -> None:
    browser = await site.member()

    answer = await browser.post(
        "/account",
        data={"csrf": await site.csrf(browser), "action": "delete", "sure": "yes"},
        headers=ORIGIN,
    )

    assert answer.status_code == 200


class TestDeletion:
    async def test_the_code_knows_every_table_with_something_of_a_user(
        self, store: ImplementsDatabase
    ) -> None:
        assert await _user_tables(store) == {*account_data.TABLES, "users"}

    async def test_it_leaves_nothing_of_the_user_in_any_table(self, site: Site) -> None:
        user_id = await _fill(site)

        filled = {
            table
            for table in account_data.TABLES
            if await site.value(
                f"SELECT count(*) FROM {table} WHERE user_id = ?", user_id
            )
            != 0
        }

        await _delete(site)

        row = await site.store.fetch_one("SELECT * FROM users WHERE id = ?", (user_id,))
        assert filled == account_data.TABLES
        assert row is not None
        assert (row["status"], row["email"]) == ("deleted", None)
        assert (row["timezone"], row["interests_json"]) == ("UTC", "{}")

        for table in account_data.TABLES:
            count = f"SELECT count(*) FROM {table} WHERE user_id = ?"
            assert await site.value(count, user_id) == 0

        for table, rows in (await site.dump()).items():
            assert not any(ANN in value for values in rows for value in values), table

    async def test_the_audit_log_names_the_id_and_the_other_reader_stays(
        self, site: Site
    ) -> None:
        user_id = await _fill(site)
        await site.member(BOB)

        await _delete(site)

        entry = await site.store.fetch_one(
            "SELECT actor, target FROM audit_log WHERE action = 'user.delete'"
        )

        assert entry == {"actor": "user", "target": user_id}

        assert await site.value("SELECT status FROM users WHERE email = ?", BOB) == (
            "active"
        )

    async def test_a_digest_with_the_provider_keeps_its_row_without_the_address(
        self, site: Site
    ) -> None:
        user_id = await _fill(site)

        await site.store.execute(
            "UPDATE deliveries SET state = 'sending' WHERE local_date = '2026-12-25'"
        )

        await _delete(site)

        rows = await site.store.fetch_all(
            "SELECT state FROM deliveries WHERE user_id = ?", (user_id,)
        )

        assert rows == [{"state": "sending"}]

    async def test_the_suppression_outlives_the_account(self, site: Site) -> None:
        await _fill(site)
        await _delete(site)

        await site.ctx.suppressions.add(
            keys.mac(site.ctx.keys.email[0], ANN), SuppressionReason.COMPLAINT
        )

        await site.store.execute("DELETE FROM rate_limits")

        await site.ask(site.browser(), "/signup", ANN)

        assert await site.value("SELECT count(*) FROM suppressions") == 1
        assert await site.value("SELECT count(*) FROM outbox") == 0

    async def test_a_suppression_made_before_survives_the_deletion(
        self, site: Site
    ) -> None:
        user_id = await _fill(site)

        await site.ctx.suppressions.add(
            keys.mac(site.ctx.keys.email[0], ANN), SuppressionReason.HARD_BOUNCE
        )

        headers = {
            **ORIGIN,
            "authorization": f"Bearer {await _session(site, user_id)}",
        }

        answer = await site.browser().delete("/api/me", headers=headers)

        assert answer.status_code == 200
        assert await site.value("SELECT reason FROM suppressions") == "hard_bounce"

    async def test_the_address_can_sign_up_again_as_a_new_user(
        self, site: Site
    ) -> None:
        first = await _fill(site)
        await _delete(site)

        await site.member()

        assert await site.user_id() != first
        assert await site.value("SELECT count(*) FROM deliveries") == 0

    @pytest.mark.parametrize("fields", [{"action": "delete"}, {"action": "other"}])
    async def test_without_the_box_ticked_nothing_is_deleted(
        self, site: Site, fields: dict[str, str]
    ) -> None:
        browser = await site.member()

        answer = await browser.post(
            "/account",
            data={"csrf": await site.csrf(browser), **fields},
            headers=ORIGIN,
        )

        assert answer.status_code == 400
        assert await site.value("SELECT status FROM users") == "active"


async def _session(site: Site, user_id: str) -> str:
    from app.web import tokens  # noqa: PLC0415

    token = tokens.new()
    site.private.add(token)

    await site.ctx.sessions.add(
        tokens.digest(token), user_id=user_id, authenticated_at=site.ctx.clock.now()
    )

    return token


async def test_the_export_has_every_table_of_the_user(site: Site) -> None:
    user_id = await _fill(site)
    browser = await site.member()
    await site.ctx.suppressions.hold(keys.mac(site.ctx.keys.email[1], ANN), days=3)
    await site.store.execute("UPDATE users SET soft_bounces = 3, canary = 1")

    await site.ctx.audit_log.add(
        "entry", actor="Olga Operator", action="user.canary", target=user_id
    )

    answer = await browser.get("/api/me/export")

    exported = answer.json()

    assert set(exported) - {"exported_at"} == (
        await _user_tables(site.store) | account_data.KEPT
    )

    assert all(rows for table, rows in exported.items())
    assert exported["users"][0]["soft_bounces"] == 3
    assert exported["users"][0]["canary"] is True
    assert exported["suppressions"][0]["reason"] == "soft_bounce"
    assert exported["audit_log"][0]["action"] == "user.canary"
    assert "Olga" not in answer.text


async def test_deleting_through_the_api_forgets_the_browser_too(site: Site) -> None:
    browser = await site.member()
    token = (await browser.get("/api/me")).json()["csrf_token"]

    await browser.delete("/api/me", headers={**ORIGIN, "x-csrf-token": token})

    assert dict(browser.cookies) == {}


async def test_unsubscribing_tells_when_the_account_is_gone(site: Site) -> None:
    user_id = await _fill(site)

    first = await account.unsubscribe(site.ctx, user_id)
    again = await account.unsubscribe(site.ctx, user_id)
    await account.delete(site.ctx, user_id)

    assert (first, again) == (True, True)
    assert not await account.unsubscribe(site.ctx, user_id)
    assert not await account.unsubscribe(site.ctx, "nobody")
