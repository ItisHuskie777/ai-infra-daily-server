from collections.abc import Sequence
from datetime import datetime

from app.adapters.database import ImplementsDatabase
from app.models import Model
from app.repositories._common import placeholders
from app.timestamps import to_iso


class UnwelcomeMail(Model):
    """Mails, and not events: one mail can be reported twice."""

    bounces: int
    complaints: int


_REPORTED = (
    "SELECT COUNT(DISTINCT CASE WHEN type <> 'complaint' "
    "THEN COALESCE(provider_message_id, id) END) AS bounces, "
    "COUNT(DISTINCT CASE WHEN type = 'complaint' "
    "THEN COALESCE(provider_message_id, id) END) AS complaints "
    "FROM email_events e WHERE type IN ('hard_bounce', 'soft_bounce', 'complaint') "
    "AND mail_sent_at > ? AND COALESCE(sender_domain, '') {comparison} ? "
    # The automatic reply of somebody on holiday comes back as a soft bounce of a mail
    # that arrived.
    "AND NOT (type = 'soft_bounce' AND EXISTS (SELECT 1 FROM email_events d "
    "WHERE d.provider_message_id = e.provider_message_id AND d.type = 'delivered'))"
)


class MailReputationRepository:
    """What was sent since a moment and what the provider reported of it. An event is
    placed by the time its mail was sent, so one that is late counts from its arrival
    as if it had come at once, and one about an older mail never counts."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def reported_of(
        self, sender_domain: str, *, since: datetime
    ) -> UnwelcomeMail:
        return await self._reported("=", sender_domain, since)

    async def reported_of_others(
        self, sender_domain: str, *, since: datetime
    ) -> UnwelcomeMail:
        """Of every other sender, an unknown one included."""

        return await self._reported("<>", sender_domain, since)

    async def digests_sent(self, *, since: datetime) -> int:
        row = await self._db.fetch_one(
            # NOTE: Not a join: for one, PostgreSQL reads a month of `deliveries`.
            "SELECT COALESCE(SUM((SELECT COUNT(*) FROM deliveries d "
            "WHERE d.batch_id = b.id AND d.state = 'sent')), 0) AS mails "
            "FROM send_batches b WHERE b.state = 'sent' AND b.finished_at > ?",
            (to_iso(since),),
        )

        assert row is not None

        return int(str(row["mails"]))

    async def account_mails_sent(
        self, buckets: Sequence[str], *, since: datetime
    ) -> int:
        """A mail leaves no row once it is sent. The hourly limits count what was
        queued, and the outbox holds what still waits. The hour of `since` is counted
        whole."""

        hour = since.replace(minute=0, second=0, microsecond=0)

        row = await self._db.fetch_one(
            "SELECT (SELECT COALESCE(SUM(count), 0) FROM rate_limits "  # nosec B608
            f"WHERE bucket_hmac IN ({placeholders(len(buckets))}) "
            "AND window_start >= ?) - (SELECT COUNT(*) FROM outbox "
            "WHERE state IN ('queued', 'sending')) AS mails",
            (*buckets, to_iso(hour)),
        )

        assert row is not None

        return max(0, int(str(row["mails"])))

    async def drop_waiting_confirmations(self) -> int:
        """Those in the hands of a worker too: it looks for each before it sends it."""

        return await self._db.execute(
            "DELETE FROM outbox WHERE kind = 'confirm' "
            "AND state IN ('queued', 'sending')"
        )

    async def _reported(
        self, comparison: str, sender_domain: str, since: datetime
    ) -> UnwelcomeMail:
        row = await self._db.fetch_one(
            _REPORTED.format(comparison=comparison), (to_iso(since), sender_domain)
        )

        assert row is not None

        return UnwelcomeMail(
            bounces=int(str(row["bounces"])), complaints=int(str(row["complaints"]))
        )
