"""Rows written straight into a store, for tests about data that has grown old."""

from datetime import UTC
from datetime import datetime
from datetime import timedelta

from app.adapters.database import ImplementsDatabase
from app.timestamps import to_iso

# What a row needs besides the values a test is about.
_DEFAULTS: dict[str, dict[str, object]] = {
    "sources": {
        "name": "Alpha",
        "kind": "rss",
        "category": "media",
        "language": "en",
        "config_json": '{"kind":"rss","url":"https://alpha.example.org/feed"}',
    },
    "users": {
        "status": "active",
        "timezone": "UTC",
        "delivery_hour": 8,
        "digest_style": "balanced",
        "jitter_slot": 0,
    },
    "items": {
        "source_id": "alpha",
        "kind": "media",
        "url": "https://alpha.example.org/a",
        "canonical_url": "https://alpha.example.org/a",
        "title": "A",
        "language": "en",
        "text": "Text.",
        "comments_json": '[{"id":"c","text":"C"}]',
        "embedding": b"\x00\x00\x80\x3f",
    },
    "events": {"title": "E"},
    "threads": {"title": "T"},
    "event_summaries": {
        "headline": "H",
        "summary": "S",
        "language": "en",
        "payload_json": "{}",
        "item_ids_json": "[]",
        "item_kinds_json": "{}",
        "topics_json": "[]",
        "title_key": "h",
    },
    "editions": {"run_id": "r", "state": "published"},
    "edition_entries": {
        "signature": "s",
        "summary_signature": "s",
        "section": "models",
        "rank": 1,
        "score": 0.5,
        "topics_json": "[]",
        "item_ids_json": "[]",
        "signals_json": "{}",
        "view_json": '{"title":"H","summary":"S","language":"en","url":null,'
        '"domain":null}',
        "title_key": "h",
    },
    "deliveries": {"state": "sent", "placements_json": '[["e","s","models",0]]'},
    "send_batches": {"state": "sent"},
    "email_events": {"type": "delivered"},
    "login_tokens": {"email_hmac": "m", "purpose": "confirm", "nonce_hash": "n"},
    "outbox": {
        "kind": "login",
        "email": "a@example.org",
        "payload_json": "{}",
        "state": "queued",
    },
    "rate_limits": {"count": 1},
    "runs": {"kind": "content", "stage": "publish", "outcome": "failed"},
    "source_runs": {"source_id": "alpha", "ok": 1},
    "audit_log": {"actor": "ops", "action": "flag.pause"},
}
# The columns that hold a time which the row cannot do without.
_TIMES: dict[str, tuple[str, ...]] = {
    "sources": ("created_at", "updated_at"),
    "users": ("created_at", "updated_at"),
    "items": ("published_at", "first_seen_at"),
    "events": ("created_at", "updated_at"),
    "threads": ("first_seen_at", "last_seen_at"),
    "event_summaries": ("created_at",),
    "editions": ("created_at", "published_at", "released_at"),
    "deliveries": ("available_at", "due_at", "expires_at", "created_at"),
    "send_batches": ("available_at", "created_at"),
    "email_events": ("created_at",),
    "login_tokens": ("created_at", "expires_at"),
    "sessions": ("created_at", "last_seen_at", "expires_at"),
    "outbox": ("available_at", "created_at", "expires_at"),
    "runs": ("started_at", "finished_at"),
    "source_runs": ("started_at", "finished_at"),
    "audit_log": ("created_at",),
    "suppressions": ("created_at",),
}


def ago(**span: float) -> str:
    return to_iso(datetime.now(UTC) - timedelta(**span))


def date_ago(days: int) -> str:
    return ago(days=days)[:10]


async def add(
    store: ImplementsDatabase, table: str, *, at: str | None = None, **values: object
) -> None:
    """`at` is the time in every column of `_TIMES` that `values` does not name."""

    moment = at or ago()
    times: dict[str, object] = dict.fromkeys(_TIMES.get(table, ()), moment)
    row = _DEFAULTS.get(table, {}) | times | values
    marks = ", ".join("?" * len(row))

    await store.execute(
        f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})", tuple(row.values())
    )


async def add_delivery(
    store: ImplementsDatabase, user_id: str, *, days: int, **values: object
) -> str:
    date = date_ago(days)
    delivery_id = f"{user_id}:{date}"

    await add(
        store,
        "deliveries",
        at=ago(days=days),
        **{"id": delivery_id, "user_id": user_id, "local_date": date} | values,
    )

    return delivery_id


async def left(store: ImplementsDatabase, table: str, key: str = "id") -> list[str]:
    rows = await store.fetch_all(f"SELECT {key} AS key FROM {table} ORDER BY {key}")

    return [str(row["key"]) for row in rows]
