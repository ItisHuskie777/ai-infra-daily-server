from datetime import timedelta
from enum import StrEnum

from app.adapters.database import ImplementsDatabase
from app.outbox_payload import OutboxPayload


class OutboxKind(StrEnum):
    CONFIRM = "confirm"
    LOGIN = "login"
    UNSUBSCRIBE = "unsubscribe"


class OutboxQueueRepository:
    """Adds account mail; the delivery workers send it."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def add(
        self,
        outbox_id: str,
        *,
        user_id: str,
        kind: OutboxKind,
        payload: OutboxPayload,
        lifetime: timedelta,
    ) -> None:
        """Goes to the stored address of the user. For an id that no user has, the
        statement runs and adds nothing."""

        await self._db.execute(
            "INSERT INTO outbox (id, kind, user_id, email, payload_json, state, "
            "available_at, expires_at, created_at) "
            "SELECT ?, ?, u.id, u.email, ?, 'queued', app_now(), app_now_plus(?), "
            "app_now() FROM users u WHERE u.id = ? AND u.email IS NOT NULL",
            (
                outbox_id,
                kind,
                payload.model_dump_json(),
                lifetime.total_seconds(),
                user_id,
            ),
        )

    async def drop(self, outbox_id: str) -> None:
        """Takes back a mail that was added in the same `atomic` block."""

        await self._db.execute("DELETE FROM outbox WHERE id = ?", (outbox_id,))
