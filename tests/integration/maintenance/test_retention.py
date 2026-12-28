"""Which rows the daily purge takes and which it leaves, table by table. Each row that
stays is there for a reader of the row: the delivery, the content run or an alert."""

from datetime import timedelta

import pytest

from app import settings
from app.maintenance import retention
from app.maintenance import run
from app.maintenance.context import MaintenanceContext
from app.maintenance.run import MaintenanceOutcome
from tests.fakes import rows
from tests.fakes.rows import ago
from tests.fakes.rows import left


async def _purge(ctx: MaintenanceContext) -> None:
    figures = await run.run_maintenance(ctx)
    assert figures.outcome is MaintenanceOutcome.SUCCEEDED


class TestAccounts:
    async def test_sessions_end_by_age_or_by_silence(
        self, ctx: MaintenanceContext
    ) -> None:
        store = ctx.database
        await rows.add(store, "users", id="u")
        soon = ago(days=-1)

        for token, seen, expires in (
            ("live", ago(days=13), soon),
            ("silent", ago(days=15), soon),
            ("over", ago(), ago(minutes=1)),
        ):
            await rows.add(
                store,
                "sessions",
                token_hash=token,
                user_id="u",
                last_seen_at=seen,
                expires_at=expires,
            )

        await _purge(ctx)

        assert await left(store, "sessions", "token_hash") == ["live"]

    async def test_expired_links_mails_and_old_counters_go(
        self, ctx: MaintenanceContext
    ) -> None:
        store = ctx.database
        await rows.add(store, "users", id="u")

        for name, expires in (("live", ago(minutes=-5)), ("over", ago(minutes=1))):
            await rows.add(
                store, "login_tokens", token_hash=name, user_id="u", expires_at=expires
            )

            await rows.add(store, "outbox", id=name, user_id="u", expires_at=expires)

        for hours in (1, 23, 25):
            await rows.add(
                store,
                "rate_limits",
                bucket_hmac=f"{hours:02}",
                window_start=ago(hours=hours),
            )

        await _purge(ctx)

        assert await left(store, "login_tokens", "token_hash") == ["live"]
        assert await left(store, "outbox") == ["live"]
        assert await left(store, "rate_limits", "bucket_hmac") == ["01", "23"]

    async def test_a_sign_up_that_nobody_confirmed_goes_after_a_week(
        self, ctx: MaintenanceContext
    ) -> None:
        store = ctx.database

        for name, days in (("new", 6), ("old", 8), ("old-returning", 8)):
            await rows.add(store, "users", id=name, status="pending", at=ago(days=days))

        for name, minutes in (("old", 1), ("old-returning", -10)):
            await rows.add(
                store,
                "login_tokens",
                token_hash=name,
                user_id=name,
                expires_at=ago(minutes=minutes),
            )

        await _purge(ctx)

        assert await left(store, "users") == ["new", "old-returning"]

    async def test_who_left_goes_after_a_month_with_everything_stored(
        self, ctx: MaintenanceContext
    ) -> None:
        store = ctx.database
        await rows.add(store, "sources", id="alpha")
        old, recent = ago(days=31), ago(days=29)

        for name, status, changed in (
            ("active", "active", old),
            ("suspended", "suspended", old),
            ("left", "unsubscribed", old),
            ("left-lately", "unsubscribed", recent),
            ("left-changed", "unsubscribed", recent),
        ):
            await rows.add(
                store, "users", id=name, status=status, updated_at=changed, at=old
            )

            await rows.add(store, "user_sources", user_id=name, source_id="alpha")

        for name, deleted_at in (("gone", old), ("gone-lately", recent)):
            await rows.add(
                store,
                "users",
                id=name,
                status="deleted",
                deleted_at=deleted_at,
                at=ago(days=90),
            )

        await _purge(ctx)

        kept = ["active", "left-changed", "left-lately", "suspended"]

        assert await left(store, "users") == [
            "active",
            "gone-lately",
            "left-changed",
            "left-lately",
            "suspended",
        ]

        assert await left(store, "user_sources", "user_id") == kept

    async def test_an_account_waits_for_the_digest_that_is_with_the_provider(
        self, ctx: MaintenanceContext
    ) -> None:
        store = ctx.database

        for name, state in (("waits", "sending"), ("ended", "unknown")):
            await rows.add(
                store,
                "users",
                id=name,
                status="deleted",
                deleted_at=ago(days=31),
                at=ago(days=40),
            )

            await rows.add_delivery(store, name, days=1, state=state)

        await _purge(ctx)

        assert await left(store, "users") == ["waits"]
        assert await left(store, "deliveries", "user_id") == ["waits"]


class TestDeliveries:
    async def test_the_list_of_stories_goes_first_and_the_delivery_later(
        self, ctx: MaintenanceContext
    ) -> None:
        store = ctx.database
        await rows.add(store, "users", id="u")

        for days in (1, 13, 15, 29, 32):
            await rows.add_delivery(store, "u", days=days)

        await _purge(ctx)

        kept = await store.fetch_all(
            "SELECT local_date FROM deliveries WHERE placements_json IS NOT NULL"
        )

        assert await left(store, "deliveries", "local_date") == [
            rows.date_ago(days) for days in (29, 15, 13, 1)
        ]

        assert {row["local_date"] for row in kept} == {
            rows.date_ago(1),
            rows.date_ago(13),
        }

    @pytest.mark.parametrize("state", ["queued", "claimed", "built", "sending"])
    async def test_an_open_delivery_and_its_batch_and_edition_stay_as_they_are(
        self, state: str, ctx: MaintenanceContext
    ) -> None:
        store = ctx.database
        await rows.add(store, "users", id="u")
        await rows.add(store, "send_batches", id="b", state="sending", at=ago(days=40))

        for name, days in (("named", 40), ("not-named", 40), ("newest", 39)):
            await rows.add(store, "editions", id=name, at=ago(days=days))

        delivery = await rows.add_delivery(
            store, "u", days=40, state=state, edition_id="named", batch_id="b"
        )

        before = await store.fetch_one("SELECT * FROM deliveries")
        await _purge(ctx)

        assert await left(store, "deliveries") == [delivery]
        assert await store.fetch_one("SELECT * FROM deliveries") == before
        assert await left(store, "send_batches") == ["b"]
        assert await left(store, "editions") == ["named", "newest"]

    async def test_a_batch_goes_after_its_deliveries(
        self, ctx: MaintenanceContext
    ) -> None:
        store = ctx.database
        await rows.add(store, "users", id="u")

        for name, state, days in (
            ("ended", "sent", 32),
            ("empty", "dissolved", 32),
            ("open", "pending", 32),
            ("new", "sent", 1),
            ("used", "sent", 32),
        ):
            await rows.add(
                store, "send_batches", id=name, state=state, at=ago(days=days)
            )

        await rows.add_delivery(store, "u", days=32, batch_id="ended")
        await rows.add_delivery(store, "u", days=29, batch_id="used")

        await _purge(ctx)

        assert await left(store, "send_batches") == ["new", "open", "used"]

    async def test_no_stored_message_outlives_its_use_or_an_account_in_it(
        self, ctx: MaintenanceContext
    ) -> None:
        """No worker runs that would do it, as after a long pause of the service."""

        store = ctx.database
        await rows.add(store, "users", id="active")
        await rows.add(store, "users", id="gone", status="deleted", deleted_at=ago())

        for name, user_id, hours in (
            ("fresh", "active", 22),
            ("useless", "active", 25),
            ("left", "gone", 1),
        ):
            await rows.add(
                store,
                "send_batches",
                id=name,
                state="sending",
                at=ago(hours=hours),
                payload=b"addresses",
            )

            await rows.add_delivery(
                store, user_id, days=hours // 24, state="sending", batch_id=name
            )

        await _purge(ctx)

        assert await store.fetch_all(
            "SELECT id FROM send_batches WHERE payload IS NOT NULL"
        ) == [{"id": "fresh"}]

        assert len(await left(store, "send_batches")) == 3

    async def test_a_hold_goes_when_it_is_over_and_a_reason_for_good_stays(
        self, ctx: MaintenanceContext
    ) -> None:
        store = ctx.database

        for name, expires_at in (
            ("over", ago(minutes=1)),
            ("held", ago(minutes=-5)),
            ("for good", None),
        ):
            await rows.add(
                store,
                "suppressions",
                email_hmac=name,
                reason="soft_bounce",
                at=ago(days=500),
                expires_at=expires_at,
            )

        await _purge(ctx)

        assert await left(store, "suppressions", "email_hmac") == ["for good", "held"]

    async def test_reports_of_the_provider_stay_for_ninety_days(
        self, ctx: MaintenanceContext
    ) -> None:
        for days in (89, 91):
            await rows.add(
                ctx.database,
                "email_events",
                id=str(days),
                provider_event_id=str(days),
                at=ago(days=days),
            )

        await _purge(ctx)

        assert await left(ctx.database, "email_events") == ["89"]


class TestEditions:
    async def test_an_edition_goes_after_its_hours_with_its_entries(
        self, ctx: MaintenanceContext
    ) -> None:
        store = ctx.database

        for name, state, hours in (
            ("gated", "gated", 80),
            ("held", "held", 80),
            ("new", "published", 1),
            ("old", "published", 73),
            ("older", "published", 74),
            ("within", "published", 71),
        ):
            await rows.add(store, "editions", id=name, state=state, at=ago(hours=hours))
            await rows.add(store, "edition_entries", edition_id=name, event_id="e")

            await rows.add(
                store, "edition_pairs", edition_id=name, event_a="a", event_b="b"
            )

        await _purge(ctx)

        for table, key in (
            ("editions", "id"),
            ("edition_entries", "edition_id"),
            ("edition_pairs", "edition_id"),
        ):
            assert await left(store, table, key) == ["new", "within"]

    async def test_what_each_group_of_readers_gets_now_stays_however_old(
        self, ctx: MaintenanceContext
    ) -> None:
        """No content run for a week, then one whose edition only the canary readers
        may have yet."""

        store = ctx.database

        for name, state, days in (
            ("oldest", "published", 9),
            ("released", "published", 8),
            ("revoked", "revoked", 7),
        ):
            await rows.add(store, "editions", id=name, state=state, at=ago(days=days))

        await rows.add(
            store,
            "editions",
            id="canary",
            at=ago(days=5),
            released_at=ago(minutes=-10),
        )

        await _purge(ctx)

        assert await left(store, "editions") == ["canary", "released"]


class TestContent:
    async def test_a_summary_stays_while_an_edition_names_it(
        self, ctx: MaintenanceContext
    ) -> None:
        store = ctx.database
        await rows.add(store, "events", id="e")

        for signature, days in (("new", 29), ("old", 31), ("shown", 31)):
            await rows.add(
                store,
                "event_summaries",
                event_id="e",
                signature=signature,
                at=ago(days=days),
            )

        await rows.add(store, "editions", id="newest", at=ago(days=31))

        await rows.add(
            store,
            "edition_entries",
            edition_id="newest",
            event_id="e",
            summary_signature="shown",
        )

        await _purge(ctx)

        assert await left(store, "event_summaries", "signature") == ["new", "shown"]

    async def test_an_item_loses_its_text_a_month_after_it_was_found(
        self, ctx: MaintenanceContext
    ) -> None:
        store = ctx.database
        await rows.add(store, "sources", id="alpha")

        for name, published, seen, vector in (
            ("found-lately", 60, 1, b"v"),
            ("never-embedded", 40, 40, None),
            ("new", 1, 1, b"v"),
            ("old", 40, 40, b"v"),
        ):
            await rows.add(
                store,
                "items",
                id=name,
                published_at=ago(days=published),
                first_seen_at=ago(days=seen),
                embedding=vector,
            )

        await _purge(ctx)

        kept = await store.fetch_all(
            "SELECT id, text, comments_json, length(embedding) AS size FROM items "
            "ORDER BY id"
        )

        cleared = {"text": "", "comments_json": "[]", "size": 0}
        assert [row["id"] for row in kept if row["text"]] == ["found-lately", "new"]

        assert [dict(row) for row in kept if not row["text"]] == [
            {"id": "never-embedded", **cleared},
            {"id": "old", **cleared},
        ]

    async def test_rows_that_nothing_names_go_from_the_item_to_the_thread(
        self, ctx: MaintenanceContext
    ) -> None:
        store = ctx.database
        await rows.add(store, "sources", id="alpha")
        old = ago(days=91)
        cases = ("dead", "lately", "shown", "undated")

        for name in cases:
            await rows.add(store, "threads", id=name, at=old)

            await rows.add(
                store,
                "events",
                id=name,
                thread_id=name,
                at=old,
                updated_at=ago(days=89) if name == "lately" else old,
            )

            await rows.add(
                store,
                "items",
                id=name,
                event_id=name,
                published_at=ago(days=91, minutes=10)
                if name == "undated"
                else ago(days=92),
                first_seen_at=old,
            )

        await rows.add(
            store, "items", id="loose", published_at=ago(days=100), first_seen_at=old
        )

        # Published long ago and found now: the next run is still to look at it.
        await rows.add(
            store,
            "items",
            id="found-lately",
            published_at=ago(days=100),
            first_seen_at=ago(days=1),
        )

        await rows.add(store, "editions", id="newest", at=old)
        await rows.add(store, "edition_entries", edition_id="newest", event_id="shown")

        await _purge(ctx)

        assert await left(store, "items") == [
            "found-lately",
            "lately",
            "shown",
            "undated",
        ]

        assert await left(store, "events") == ["lately", "shown", "undated"]
        assert await left(store, "threads") == ["lately", "shown", "undated"]


class TestRecords:
    async def test_run_records_go_but_for_the_last_publication(
        self, ctx: MaintenanceContext
    ) -> None:
        store = ctx.database
        await rows.add(store, "sources", id="alpha")

        for name, outcome, days in (
            ("failed", "failed", 61),
            ("lately", "failed", 59),
            ("published", "published", 70),
            ("published-before", "published", 71),
        ):
            await rows.add(store, "runs", id=name, outcome=outcome, at=ago(days=days))

        for days in (59, 61):
            await rows.add(store, "source_runs", item_count=days, at=ago(days=days))
            await rows.add(store, "llm_usage", day=rows.date_ago(days), tokens=1)

        await _purge(ctx)

        kept = await store.fetch_all(
            "SELECT id FROM runs WHERE kind = 'content' ORDER BY id"
        )

        assert [row["id"] for row in kept] == ["lately", "published"]
        assert await left(store, "source_runs", "item_count") == ["59"]
        assert await left(store, "llm_usage", "day") == [rows.date_ago(59)]

    async def test_the_last_maintenance_that_succeeded_stays_while_the_job_fails(
        self, ctx: MaintenanceContext
    ) -> None:
        """Its age is what the alert reads. The purge of runs works here, though the run
        it belongs to fails in another step."""

        store = ctx.database

        for name, outcome, days in (
            ("before", "succeeded", 71),
            ("last", "succeeded", 70),
            ("failed", "failed", 65),
        ):
            await rows.add(
                store,
                "runs",
                id=name,
                kind="maintain",
                outcome=outcome,
                at=ago(days=days),
            )

        before = await store.now() - retention.RUN_RECORDS
        deleted = await ctx.retention.delete_runs(before=before, limit=10)

        assert deleted == 2
        assert await left(store, "runs") == ["last"]

    async def test_the_audit_log_stays_for_four_hundred_days(
        self, ctx: MaintenanceContext
    ) -> None:
        for days in (399, 401):
            await rows.add(ctx.database, "audit_log", id=str(days), at=ago(days=days))

        await _purge(ctx)

        assert await left(ctx.database, "audit_log") == ["399"]


class TestPeriods:
    def test_the_stories_a_reader_had_outlive_the_days_they_are_compared_with(
        self,
    ) -> None:
        # The delivery reads a day more than the lookback, and the date of a reader can
        # be a day from that of the purge.
        lookback = timedelta(days=settings.REPEAT_LOOKBACK_DAYS + 2)

        assert lookback < retention.PLACEMENTS < retention.DELIVERIES

    def test_a_delivery_outlives_the_links_in_its_mail(self) -> None:
        assert timedelta(days=settings.FEEDBACK_TOKEN_DAYS + 1) < retention.DELIVERIES

    def test_content_rows_outlive_the_windows_in_which_a_run_looks_for_them(
        self,
    ) -> None:
        threads = timedelta(days=settings.THREAD_INACTIVE_DAYS)
        events = timedelta(hours=settings.EVENT_WINDOW_HOURS)

        assert max(threads, events) < retention.ITEM_TEXTS < retention.CONTENT_ROWS

    def test_an_approval_is_copied_before_its_run_record_goes_and_only_once(
        self,
    ) -> None:
        names = list(run.STEPS)

        assert names.index("cookie_approvals") < names.index("run_records")
        assert retention.RUN_RECORDS < retention.AUDIT_LOG
