from datetime import datetime
from datetime import timedelta

from app import settings
from app.maintenance.batches import Batches
from app.maintenance.batches import Page
from app.maintenance.context import MaintenanceContext
from app.repositories import sessions

RATE_LIMITS = timedelta(days=1)
PENDING_USERS = timedelta(days=7)
# Of an account that was deleted or unsubscribed.
LEFT_USERS = timedelta(days=30)
PLACEMENTS = timedelta(days=14)
DELIVERIES = timedelta(days=30)
EMAIL_EVENTS = timedelta(days=90)
# The provider knows the key of a batch for less than this, so after it nobody asks for
# the same bytes again.
PAYLOADS = timedelta(days=1)
ITEM_TEXTS = timedelta(days=30)
EVENT_SUMMARIES = timedelta(days=30)
# The rows of items, events and threads, which keep a page from being taken for news
# when a feed lists it again.
CONTENT_ROWS = timedelta(days=90)
RUN_RECORDS = timedelta(days=60)
AUDIT_LOG = timedelta(days=400)
_OUTBOX_SECONDS = 3_600.0

_ROWS = 1_000
# A user takes rows of eight tables along, and an edition some thousand entries. An
# operator who withdraws an event locks many editions in order; one at a time here
# cannot meet that in a deadlock.
_USERS = 100
_EDITIONS = 1
# Whether an edition shows an event is looked up in all entries of the kept editions,
# which takes most of a millisecond.
_EVENTS = 100
# These hold a text and a vector of several kilobytes each.
_TEXTS = 200
# Readers whose deliveries are looked at in one transaction.
_READERS = 500
# An entry without a date is stored as published when it was fetched, which is within
# this time of when it is first seen.
_UNDATED = timedelta(hours=1)


async def sign_in_records(
    ctx: MaintenanceContext, now: datetime, batches: Batches
) -> None:
    keep = ctx.retention

    await batches.drain(
        lambda limit: keep.delete_ended_sessions(
            idle_since=now - sessions.IDLE, limit=limit
        ),
        size=_ROWS,
    )

    await batches.drain(
        lambda limit: keep.delete_expired_login_tokens(limit=limit), size=_ROWS
    )

    await batches.drain(
        lambda limit: keep.delete_rate_limits(before=now - RATE_LIMITS, limit=limit),
        size=_ROWS,
    )


async def outbox(ctx: MaintenanceContext, now: datetime, batches: Batches) -> None:
    """The delivery workers do the same every minute. This is for when none runs: the
    rows hold addresses and links that work."""

    batches.rows += await ctx.outbox.purge(keep_seconds=_OUTBOX_SECONDS)


async def users(ctx: MaintenanceContext, now: datetime, batches: Batches) -> None:
    keep = ctx.retention

    await batches.drain(
        lambda limit: keep.delete_pending_users(
            before=now - PENDING_USERS, limit=limit
        ),
        size=_USERS,
    )

    await batches.drain(
        lambda limit: keep.delete_unsubscribed_users(
            before=now - LEFT_USERS, limit=limit
        ),
        size=_USERS,
    )

    await batches.drain(
        lambda limit: keep.delete_deleted_users(before=now - LEFT_USERS, limit=limit),
        size=_USERS,
    )


async def deliveries(ctx: MaintenanceContext, now: datetime, batches: Batches) -> None:
    before_date = (now - DELIVERIES).date().isoformat()

    async def page(after: str) -> Page:
        last = await ctx.retention.last_user_of(after=after, limit=_READERS)

        if last is None:
            return Page(rows=0, after=None)

        rows = await ctx.retention.delete_deliveries(
            after=after, last=last, before_date=before_date
        )

        return Page(rows=rows, after=last)

    await batches.walk(page)

    await batches.drain(
        lambda limit: ctx.retention.delete_deliveries_of_deleted_users(limit=limit),
        size=_ROWS,
    )


async def placements(ctx: MaintenanceContext, now: datetime, batches: Batches) -> None:
    before_date = (now - PLACEMENTS).date().isoformat()

    async def page(after: str) -> Page:
        last = await ctx.retention.last_user_of(after=after, limit=_READERS)

        if last is None:
            return Page(rows=0, after=None)

        rows = await ctx.retention.clear_placements(
            after=after, last=last, before_date=before_date
        )

        return Page(rows=rows, after=last)

    await batches.walk(page)


async def send_batches(
    ctx: MaintenanceContext, now: datetime, batches: Batches
) -> None:
    batches.rows += await ctx.retention.clear_payloads(before=now - PAYLOADS)

    await batches.drain(
        lambda limit: ctx.retention.delete_send_batches(
            before=now - DELIVERIES, limit=limit
        ),
        size=_ROWS,
    )


async def holds(ctx: MaintenanceContext, now: datetime, batches: Batches) -> None:
    batches.rows += await ctx.retention.delete_ended_holds()


async def email_events(
    ctx: MaintenanceContext, now: datetime, batches: Batches
) -> None:
    await batches.drain(
        lambda limit: ctx.retention.delete_email_events(
            before=now - EMAIL_EVENTS, limit=limit
        ),
        size=_ROWS,
    )


async def editions(ctx: MaintenanceContext, now: datetime, batches: Batches) -> None:
    kept = timedelta(hours=settings.EDITION_RETENTION_HOURS)

    await batches.drain(
        lambda limit: ctx.retention.delete_editions(before=now - kept, limit=limit),
        size=_EDITIONS,
    )


async def event_summaries(
    ctx: MaintenanceContext, now: datetime, batches: Batches
) -> None:
    await batches.drain(
        lambda limit: ctx.retention.delete_event_summaries(
            before=now - EVENT_SUMMARIES, limit=limit
        ),
        size=_ROWS,
    )


async def item_texts(ctx: MaintenanceContext, now: datetime, batches: Batches) -> None:
    await batches.drain(
        lambda limit: ctx.retention.clear_item_texts(
            before=now - ITEM_TEXTS, limit=limit
        ),
        size=_TEXTS,
    )


async def content_rows(
    ctx: MaintenanceContext, now: datetime, batches: Batches
) -> None:
    """An item whose page may have no date is kept for good. Its row is all that says
    the page is not new: without it, a feed that still lists the page would make it a
    story of today, and readers would get it again."""

    before = now - CONTENT_ROWS

    async def page(after: str) -> Page:
        found = await ctx.retention.list_loose_items(
            before=before, after=after, limit=_EVENTS
        )

        dated = [
            item.id
            for item in found
            if item.published_at < item.first_seen_at - _UNDATED
        ]

        return Page(
            rows=await ctx.retention.delete_loose_items(dated, before=before),
            after=found[-1].id if len(found) == _EVENTS else None,
        )

    await batches.walk(page)

    await batches.drain(
        lambda limit: ctx.retention.delete_empty_events(before=before, limit=limit),
        size=_EVENTS,
    )

    await batches.drain(
        lambda limit: ctx.retention.delete_empty_threads(before=before, limit=limit),
        size=_ROWS,
    )


async def run_records(ctx: MaintenanceContext, now: datetime, batches: Batches) -> None:
    keep, before = ctx.retention, now - RUN_RECORDS

    await batches.drain(
        lambda limit: keep.delete_source_runs(before=before, limit=limit), size=_ROWS
    )

    await batches.drain(
        lambda limit: keep.delete_runs(before=before, limit=limit), size=_ROWS
    )

    await batches.drain(
        lambda limit: keep.delete_llm_usage(
            before_day=before.date().isoformat(), limit=limit
        ),
        size=_ROWS,
    )


async def audit_log(ctx: MaintenanceContext, now: datetime, batches: Batches) -> None:
    await batches.drain(
        lambda limit: ctx.retention.delete_audit_entries(
            before=now - AUDIT_LOG, limit=limit
        ),
        size=_ROWS,
    )
