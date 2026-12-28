from collections.abc import Sequence

from app.adapters.database import ImplementsDatabase
from app.models import Model
from app.models import ReaderLanguage
from app.repositories import _common
from app.repositories.deliveries import is_canary


class SourceChoice(Model):
    source_id: str
    weight: float
    muted: bool


class Recipient(Model):
    id: str
    email: str | None
    digest_style: str
    interests_json: str
    is_canary: bool
    language: ReaderLanguage = ReaderLanguage.EN
    sources: tuple[SourceChoice, ...] = ()


class LockedRecipient(Model):
    id: str
    email: str | None
    is_active: bool


class RecipientRepository:
    """What delivery may see of the accounts."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def read(
        self, user_ids: Sequence[str], *, canary_bound: str
    ) -> dict[str, Recipient]:
        choices = await self._source_choices(user_ids)
        found: dict[str, Recipient] = {}

        for ids in _common.id_lists(user_ids):
            rows = await self._db.fetch_all(
                "SELECT u.id, u.email, u.digest_style, u.interests_json, "  # nosec B608
                "u.language, "
                f"CASE WHEN {is_canary('u')} THEN 1 ELSE 0 END AS is_canary "
                f"FROM users u WHERE u.id IN ({_common.placeholders(len(ids))})",
                (canary_bound, *ids),
            )

            for row in rows:
                id = str(row["id"])

                found[id] = Recipient(
                    id=id,
                    email=None if row["email"] is None else str(row["email"]),
                    digest_style=str(row["digest_style"]),
                    interests_json=str(row["interests_json"]),
                    language=ReaderLanguage(str(row["language"])),
                    is_canary=bool(row["is_canary"]),
                    sources=tuple(choices.get(id, ())),
                )

        return found

    async def lock(self, user_ids: Sequence[str]) -> dict[str, LockedRecipient]:
        """MUST be called in an `atomic` block, at whose end the locks go. A user whose
        row is being changed, or is in a batch another worker is opening, is missing
        from the answer."""

        found: dict[str, LockedRecipient] = {}

        for ids in _common.id_lists(user_ids):
            rows = await self._db.fetch_all(
                "SELECT id, email, status FROM users "  # nosec B608
                f"WHERE id IN ({_common.placeholders(len(ids))}) "
                f"ORDER BY id {self._db.dialect.skip_locked}",
                ids,
            )

            for row in rows:
                id = str(row["id"])

                found[id] = LockedRecipient(
                    id=id,
                    email=None if row["email"] is None else str(row["email"]),
                    is_active=row["status"] == "active",
                )

        return found

    async def suppressed(self, email_hmacs: Sequence[str]) -> set[str]:
        """The ones of `email_hmacs` that must get no digest now, held ones included."""

        found: set[str] = set()

        for hmacs in _common.id_lists(email_hmacs):
            rows = await self._db.fetch_all(
                "SELECT email_hmac FROM suppressions "  # nosec B608
                f"WHERE email_hmac IN ({_common.placeholders(len(hmacs))}) "
                "AND (expires_at IS NULL OR expires_at > app_now())",
                hmacs,
            )

            found.update(str(row["email_hmac"]) for row in rows)

        return found

    async def suppress_invalid(self, email_hmac: str) -> None:
        """An earlier reason stays: a complaint weighs more than a bad address."""

        await self._db.execute(
            "INSERT INTO suppressions (email_hmac, reason, created_at) "
            "VALUES (?, 'invalid_address', app_now()) "
            "ON CONFLICT (email_hmac) DO NOTHING",
            (email_hmac,),
        )

    async def _source_choices(
        self, user_ids: Sequence[str]
    ) -> dict[str, list[SourceChoice]]:
        found: dict[str, list[SourceChoice]] = {}

        for ids in _common.id_lists(user_ids):
            rows = await self._db.fetch_all(
                "SELECT user_id, source_id, weight, muted FROM user_sources "  # nosec B608
                f"WHERE user_id IN ({_common.placeholders(len(ids))})",
                ids,
            )

            for row in rows:
                found.setdefault(str(row["user_id"]), []).append(
                    SourceChoice(
                        source_id=str(row["source_id"]),
                        weight=float(str(row["weight"])),
                        muted=bool(row["muted"]),
                    )
                )

        return found
