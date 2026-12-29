from app.adapters.database import ImplementsDatabase
from app.models import Model


class Identity(Model):
    """An account at the identity provider. The subject is the provider's own name for
    it, which stays when the address changes and is never given to somebody else."""

    issuer: str
    subject: str


class IdentityRepository:
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def find_user(self, identity: Identity) -> str | None:
        row = await self._db.fetch_one(
            "SELECT user_id FROM identities WHERE issuer = ? AND subject = ?",
            (identity.issuer, identity.subject),
        )

        return None if row is None else str(row["user_id"])

    async def find_of(self, user_id: str) -> Identity | None:
        row = await self._db.fetch_one(
            "SELECT issuer, subject FROM identities WHERE user_id = ?", (user_id,)
        )

        return None if row is None else Identity.model_validate(dict(row))

    async def delete_of(self, user_id: str) -> bool:
        deleted = await self._db.execute(
            "DELETE FROM identities WHERE user_id = ?", (user_id,)
        )

        return deleted == 1

    async def add(self, identity: Identity, *, user_id: str) -> bool:
        """False when the identity or the user is linked already. Nothing is changed
        then: a link is never moved."""

        added = await self._db.execute(
            "INSERT INTO identities (issuer, subject, user_id, created_at) "
            "VALUES (?, ?, ?, app_now()) ON CONFLICT DO NOTHING",
            (identity.issuer, identity.subject, user_id),
        )

        return added == 1
