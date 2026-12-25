from app.adapters.database import ImplementsDatabase

# Every table that holds rows of a user, with what an export shows of it. Hashes of
# tokens and the text of an unsent link stay out: they are the service's credentials.
_EXPORTED = {
    "consents": "text_version, requested_at, confirmed_at, ip",
    "deliveries": (
        "local_date, state, subject, placements_json, due_at, created_at, finished_at"
    ),
    "email_events": "type, delivery_id, created_at",
    "login_tokens": "purpose, created_at, expires_at, used_at",
    "outbox": "kind, email, state, created_at, expires_at",
    "reactions": (
        "delivery_id, kind, event_id, source_id, question, answer, signal, created_at"
    ),
    "sessions": "created_at, expires_at, last_seen_at",
    "user_sources": "source_id, weight, muted",
}
_ACCOUNT = (
    "id, email, status, timezone, delivery_hour, digest_style, interests_json, "
    "created_at, verified_at, updated_at"
)
TABLES = frozenset(_EXPORTED)

type Rows = list[dict[str, object]]


class AccountDataRepository:
    """Everything the service stores about one user, to hand out or to remove."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def export(self, user_id: str) -> dict[str, Rows]:
        found = {"users": await self._rows("users", _ACCOUNT, "id", user_id)}

        for table, columns in _EXPORTED.items():
            found[table] = await self._rows(table, columns, "user_id", user_id)

        return found

    async def erase(self, user_id: str) -> None:
        """Leaves the row of the user without anything personal, and a digest that is
        with the provider now, whose outcome is still to be recorded. The daily purge
        takes both. MUST run inside an `atomic` block that has locked the user."""

        await self._db.execute(
            "UPDATE users SET status = 'deleted', email = NULL, timezone = 'UTC', "
            "delivery_hour = 0, digest_style = 'balanced', interests_json = '{}', "
            "interests_version = interests_version + 1, canary = 0, soft_bounces = 0, "
            "verified_at = NULL, updated_at = app_now(), deleted_at = app_now() "
            "WHERE id = ?",
            (user_id,),
        )

        for table in _EXPORTED:
            unfinished = " AND state <> 'sending'" if table == "deliveries" else ""

            await self._db.execute(
                f"DELETE FROM {table} WHERE user_id = ?{unfinished}",  # nosec B608
                (user_id,),
            )

    async def _rows(self, table: str, columns: str, key: str, user_id: str) -> Rows:
        rows = await self._db.fetch_all(
            f"SELECT {columns} FROM {table} WHERE {key} = ? ORDER BY 1, 2",  # nosec B608
            (user_id,),
        )

        return [dict(row) for row in rows]
