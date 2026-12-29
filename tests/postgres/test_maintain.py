"""`aid maintain` on the engine and in the role of the service, and its neighbours."""

import asyncio
import os
import subprocess
import sys
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path

import pytest

from app.adapters.database import ImplementsDatabase
from app.adapters.postgres import PostgresDatabase
from app.repositories.retention import RetentionRepository
from tests.fakes import rows
from tests.fakes import stores
from tests.fakes.rows import ago
from tests.fakes.rows import left

pytestmark = pytest.mark.postgres


async def _run(url: str) -> subprocess.CompletedProcess[str]:
    return await asyncio.to_thread(
        subprocess.run,
        [Path(sys.executable).parent / "aid", "maintain"],
        env={**os.environ, "LOG_LEVEL": "INFO", "DATABASE_URL": url},
        capture_output=True,
        text=True,
        check=False,
    )


async def _fill(store: ImplementsDatabase) -> None:
    """At least one row for every statement of the purge."""

    old = ago(days=500)
    await rows.add(store, "sources", id="alpha")

    for name, status in (
        ("active", "active"),
        ("deleted", "deleted"),
        ("pending", "pending"),
        ("unsubscribed", "unsubscribed"),
    ):
        await rows.add(
            store,
            "users",
            id=name,
            status=status,
            at=old,
            deleted_at=old if status == "deleted" else None,
            interests_json='{"topics": ["cuda"]}',
        )

        await rows.add(store, "user_sources", user_id=name, source_id="alpha")

        await rows.add(
            store,
            "consents",
            id=name,
            user_id=name,
            text_version="1",
            requested_at=old,
        )

    await rows.add(store, "send_batches", id="b", at=old)
    await rows.add_delivery(store, "active", days=500, batch_id="b")
    await rows.add_delivery(store, "active", days=20)
    await rows.add_delivery(store, "deleted", days=1)
    await rows.add(store, "sessions", token_hash="s", user_id="active", at=old)
    await rows.add(store, "login_tokens", token_hash="l", user_id="active", at=old)
    await rows.add(store, "outbox", id="o", user_id="active", at=old)
    await rows.add(store, "rate_limits", bucket_hmac="r", window_start=old)
    await rows.add(store, "email_events", id="v", provider_event_id="v", at=old)
    await rows.add(store, "audit_log", id="old", at=old)

    await rows.add(
        store, "send_batches", id="open", state="sending", at=old, payload=b"address"
    )

    await rows.add_delivery(store, "active", days=2, state="sending", batch_id="open")

    await rows.add(
        store,
        "suppressions",
        email_hmac="h",
        reason="soft_bounce",
        at=old,
        expires_at=old,
    )

    await rows.add(store, "threads", id="t", at=old)
    await rows.add(store, "events", id="e", thread_id="t", at=old)

    await rows.add(
        store, "items", id="i", event_id="e", at=old, published_at=ago(days=501)
    )

    await rows.add(store, "event_summaries", event_id="e", signature="s", at=old)
    await rows.add(store, "source_runs", at=old)
    await rows.add(store, "llm_usage", day=old[:10], tokens=1)

    await rows.add(
        store,
        "runs",
        id="r",
        at=old,
        detail='{"outcome":"published","cookie_approval":"ops ticket 1"}',
    )

    for name, days in (("first", 500), ("newest", 1)):
        await rows.add(store, "editions", id=name, at=ago(days=days))
        await rows.add(store, "edition_entries", edition_id=name, event_id="x")

        await rows.add(
            store, "edition_pairs", edition_id=name, event_a="a", event_b="b"
        )


class TestCommand:
    async def test_the_role_of_the_job_can_do_every_step(
        self, postgres_url: str, database: PostgresDatabase
    ) -> None:
        await _fill(database)
        name = postgres_url.rpartition("/")[2]

        ended = await _run(stores.address_of(postgres_url, name, role="aid_maintain"))

        assert ended.returncode == 0, ended.stdout + ended.stderr
        assert "NOT DONE" not in ended.stdout
        assert "aid maintain: succeeded" in ended.stdout
        assert await left(database, "users") == ["active"]
        assert await left(database, "editions") == ["newest"]

        assert await left(database, "deliveries", "local_date") == [
            rows.date_ago(20),
            rows.date_ago(2),
        ]

        assert await database.fetch_all("SELECT id, payload FROM send_batches") == [
            {"id": "open", "payload": None}
        ]

        for table, key in (
            ("sessions", "token_hash"),
            ("login_tokens", "token_hash"),
            ("outbox", "id"),
            ("rate_limits", "bucket_hmac"),
            ("email_events", "id"),
            ("suppressions", "email_hmac"),
            ("event_summaries", "signature"),
            ("items", "id"),
            ("events", "id"),
            ("threads", "id"),
            ("source_runs", "source_id"),
            ("llm_usage", "day"),
        ):
            assert await left(database, table, key) == [], table

        assert await left(database, "audit_log", "action") == ["content.cookie_sources"]

    async def test_a_failed_step_makes_the_command_exit_with_1(
        self, postgres_url: str, database: PostgresDatabase
    ) -> None:
        await rows.add(database, "audit_log", id="old", at=ago(days=500))
        await database.execute("REVOKE DELETE ON users FROM aid_maintain")
        await rows.add(database, "users", id="p", status="pending", at=ago(days=9))
        name = postgres_url.rpartition("/")[2]

        ended = await _run(stores.address_of(postgres_url, name, role="aid_maintain"))

        assert ended.returncode == 1
        assert "users: 0 row(s)" in ended.stdout
        assert "aid maintain: failed" in ended.stdout
        assert await left(database, "audit_log") == []


class TestNeighbours:
    async def test_a_reader_who_confirms_at_that_moment_is_not_removed(
        self, rivals: list[PostgresDatabase]
    ) -> None:
        """The confirmation has the user locked and is not stored yet."""

        web, purge = rivals[0], RetentionRepository(rivals[1])
        before = datetime.now(UTC) - timedelta(days=7)

        for name in ("confirms", "stays-away"):
            await rows.add(web, "users", id=name, status="pending", at=ago(days=9))

        async with web.atomic():
            await web.execute(
                "UPDATE users SET status = 'active' WHERE id = 'confirms'"
            )

            async with asyncio.timeout(5):
                deleted = await purge.delete_pending_users(before=before, limit=10)

        assert deleted == 1
        assert await purge.delete_pending_users(before=before, limit=10) == 0
        assert await left(web, "users") == ["confirms"]

    async def test_a_batch_with_an_open_delivery_of_long_ago_is_not_waited_for(
        self, rivals: list[PostgresDatabase]
    ) -> None:
        """A worker stores the outcome of an old digest while the purge passes it."""

        worker, purge = rivals[0], RetentionRepository(rivals[1])
        await rows.add(worker, "users", id="u")
        await rows.add_delivery(worker, "u", days=40)
        await rows.add_delivery(worker, "u", days=41, state="sending")

        async with worker.atomic():
            await worker.execute(
                "UPDATE deliveries SET error = 'x' WHERE state = 'sending'"
            )

            async with asyncio.timeout(5):
                deleted = await purge.delete_deliveries(
                    after="", last="u", before_date=rows.date_ago(30)
                )

        assert deleted == 1
        assert await left(worker, "deliveries", "state") == ["sending"]
