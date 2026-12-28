from datetime import datetime
from enum import StrEnum

from app.adapters.database import ImplementsDatabase
from app.timestamps import to_iso


class EmailEventType(StrEnum):
    SENT = "sent"
    DELIVERED = "delivered"
    DELAYED = "delayed"
    HARD_BOUNCE = "hard_bounce"
    SOFT_BOUNCE = "soft_bounce"
    COMPLAINT = "complaint"
    FAILED = "failed"


class EmailEventRepository:
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def add(
        self,
        event_id: str,
        *,
        provider_event_id: str,
        user_id: str | None,
        delivery_id: str | None,
        message_id: str | None,
        type_: EmailEventType,
        mail_sent_at: datetime,
        sender_domain: str,
    ) -> bool:
        """False when the provider reported this event before."""

        added = await self._db.execute(
            "INSERT INTO email_events (id, provider_event_id, user_id, delivery_id, "
            "provider_message_id, type, mail_sent_at, sender_domain, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, app_now()) "
            "ON CONFLICT (provider_event_id) DO NOTHING",
            (
                event_id,
                provider_event_id,
                user_id,
                delivery_id,
                message_id,
                type_,
                to_iso(mail_sent_at),
                sender_domain,
            ),
        )

        return added == 1
