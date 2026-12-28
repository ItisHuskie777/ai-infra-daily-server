from collections.abc import Sequence

from app.adapters.database import ImplementsDatabase
from app.models import Model
from app.repositories._common import placeholders

# What an export shows of each table that holds rows of a user. Hashes of tokens and the
# text of an unsent link stay out: they are the service's credentials.


class ExportedAuditEntry(Model):
    """Without the name of the operator, who is another person."""

    action: str
    created_at: str


class ExportedConsent(Model):
    text_version: str
    requested_at: str
    confirmed_at: str | None
    ip: str | None


class ExportedDelivery(Model):
    local_date: str
    state: str
    subject: str | None
    placements_json: str | None
    due_at: str
    created_at: str
    finished_at: str | None


class ExportedEmailEvent(Model):
    type: str
    delivery_id: str | None
    created_at: str
    mail_sent_at: str | None


class ExportedLoginToken(Model):
    purpose: str
    created_at: str
    expires_at: str
    used_at: str | None


class ExportedMail(Model):
    kind: str
    email: str
    state: str
    created_at: str
    expires_at: str


class ExportedReaction(Model):
    delivery_id: str
    kind: str
    event_id: str | None
    source_id: str | None
    question: str | None
    answer: str | None
    signal: str | None
    created_at: str


class ExportedSession(Model):
    created_at: str
    expires_at: str
    last_seen_at: str
    authenticated_at: str | None


class ExportedIdentity(Model):
    issuer: str
    subject: str
    created_at: str


class ExportedSourceChoice(Model):
    source_id: str
    weight: float
    muted: bool


class ExportedSuppression(Model):
    reason: str
    created_at: str
    expires_at: str | None


class ExportedAccount(Model):
    id: str
    email: str | None
    status: str
    timezone: str
    delivery_hour: int
    digest_style: str
    language: str
    interests_json: str
    canary: bool
    soft_bounces: int
    created_at: str
    verified_at: str | None
    updated_at: str


class AccountExport(Model):
    """Each field is named after its table."""

    users: tuple[ExportedAccount, ...]
    audit_log: tuple[ExportedAuditEntry, ...]
    consents: tuple[ExportedConsent, ...]
    deliveries: tuple[ExportedDelivery, ...]
    email_events: tuple[ExportedEmailEvent, ...]
    identities: tuple[ExportedIdentity, ...]
    login_tokens: tuple[ExportedLoginToken, ...]
    outbox: tuple[ExportedMail, ...]
    reactions: tuple[ExportedReaction, ...]
    sessions: tuple[ExportedSession, ...]
    suppressions: tuple[ExportedSuppression, ...]
    user_sources: tuple[ExportedSourceChoice, ...]


# Found by the id of the user or the hash of the address, these outlive the account.
KEPT = frozenset({"audit_log", "suppressions"})
# The tables whose rows go with the user.
TABLES = frozenset(AccountExport.model_fields) - KEPT - {"users"}


class AccountDataRepository:
    """Everything the service stores about one user, to hand out or to remove."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def export(
        self, user_id: str, *, email_hmacs: Sequence[str]
    ) -> AccountExport:
        """`email_hmacs` is the address under every key."""

        return AccountExport(
            users=await self._rows("users", ExportedAccount, user_id, key="id"),
            audit_log=await self._rows(
                "audit_log", ExportedAuditEntry, user_id, key="target"
            ),
            consents=await self._rows("consents", ExportedConsent, user_id),
            deliveries=await self._rows("deliveries", ExportedDelivery, user_id),
            email_events=await self._rows("email_events", ExportedEmailEvent, user_id),
            identities=await self._rows("identities", ExportedIdentity, user_id),
            login_tokens=await self._rows("login_tokens", ExportedLoginToken, user_id),
            outbox=await self._rows("outbox", ExportedMail, user_id),
            reactions=await self._rows("reactions", ExportedReaction, user_id),
            sessions=await self._rows("sessions", ExportedSession, user_id),
            suppressions=await self._suppressions(email_hmacs),
            user_sources=await self._rows(
                "user_sources", ExportedSourceChoice, user_id
            ),
        )

    async def erase(self, user_id: str) -> None:
        """Leaves the row of the user without anything personal, and a digest that is
        with the provider now, whose outcome is still to be recorded. The daily purge
        takes both. MUST run inside an `atomic` block that has locked the user."""

        await self._db.execute(
            "UPDATE users SET status = 'deleted', email = NULL, timezone = 'UTC', "
            "delivery_hour = 0, digest_style = 'balanced', interests_json = '{}', "
            "language = 'en', "
            "interests_version = interests_version + 1, canary = 0, soft_bounces = 0, "
            "verified_at = NULL, updated_at = app_now(), deleted_at = app_now() "
            "WHERE id = ?",
            (user_id,),
        )

        for table in sorted(TABLES):
            unfinished = " AND state <> 'sending'" if table == "deliveries" else ""

            await self._db.execute(
                f"DELETE FROM {table} WHERE user_id = ?{unfinished}",  # nosec B608
                (user_id,),
            )

    async def _suppressions(
        self, email_hmacs: Sequence[str]
    ) -> tuple[ExportedSuppression, ...]:
        if len(email_hmacs) == 0:
            return ()

        rows = await self._db.fetch_all(
            "SELECT reason, created_at, expires_at FROM suppressions "  # nosec B608
            f"WHERE email_hmac IN ({placeholders(len(email_hmacs))}) ORDER BY 1, 2",
            tuple(email_hmacs),
        )

        return tuple(ExportedSuppression.model_validate(dict(row)) for row in rows)

    async def _rows[T: Model](
        self, table: str, row_type: type[T], user_id: str, *, key: str = "user_id"
    ) -> tuple[T, ...]:
        columns = ", ".join(row_type.model_fields)

        rows = await self._db.fetch_all(
            f"SELECT {columns} FROM {table} WHERE {key} = ? ORDER BY 1, 2",  # nosec B608
            (user_id,),
        )

        return tuple(row_type.model_validate(dict(row)) for row in rows)
