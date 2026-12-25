from datetime import timedelta
from enum import StrEnum

from app.adapters.database import ImplementsDatabase
from app.models import Model


class LoginPurpose(StrEnum):
    CONFIRM = "confirm"
    LOGIN = "login"


class UsedToken(Model):
    user_id: str
    purpose: LoginPurpose


class LoginTokenRepository:
    """Holds hashes only: of the token in the mail and of the nonce in the cookie of the
    browser that asked for it."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def replace(
        self,
        user_id: str,
        *,
        token_hash: str,
        nonce_hash: str,
        email_hmac: str,
        purpose: LoginPurpose,
        lifetime: timedelta,
    ) -> None:
        """Ends the earlier tokens of that browser. Those of other browsers stay, since
        anybody can ask in the name of the user. For an id that no user has, both
        statements run and change nothing."""

        await self._db.execute(
            "DELETE FROM login_tokens WHERE user_id = ? "
            "AND (nonce_hash = ? OR expires_at <= app_now())",
            (user_id, nonce_hash),
        )

        await self._db.execute(
            "INSERT INTO login_tokens (token_hash, user_id, email_hmac, purpose, "
            "nonce_hash, created_at, expires_at) "
            "SELECT ?, u.id, ?, ?, ?, app_now(), app_now_plus(?) "
            "FROM users u WHERE u.id = ?",
            (
                token_hash,
                email_hmac,
                purpose,
                nonce_hash,
                lifetime.total_seconds(),
                user_id,
            ),
        )

    async def address_of(self, token_hash: str, *, nonce_hash: str) -> str | None:
        """The address a token that can still be used belongs to."""

        row = await self._db.fetch_one(
            "SELECT u.email FROM login_tokens t JOIN users u ON u.id = t.user_id "
            "WHERE t.token_hash = ? AND t.nonce_hash = ? AND t.used_at IS NULL "
            "AND t.expires_at > app_now() AND u.email IS NOT NULL",
            (token_hash, nonce_hash),
        )

        return None if row is None else str(row["email"])

    async def owner_of(self, token_hash: str) -> str | None:
        row = await self._db.fetch_one(
            "SELECT user_id FROM login_tokens WHERE token_hash = ?", (token_hash,)
        )

        return None if row is None else str(row["user_id"])

    async def use(self, token_hash: str, *, nonce_hash: str) -> UsedToken | None:
        """One statement, so of several requests with one token one gets it."""

        rows = await self._db.execute_returning(
            "UPDATE login_tokens SET used_at = app_now() "
            "WHERE token_hash = ? AND nonce_hash = ? AND used_at IS NULL "
            "AND expires_at > app_now() RETURNING user_id, purpose",
            (token_hash, nonce_hash),
        )

        if len(rows) == 0:
            return None

        return UsedToken(
            user_id=str(rows[0]["user_id"]),
            purpose=LoginPurpose(str(rows[0]["purpose"])),
        )
