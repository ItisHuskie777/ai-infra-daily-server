from datetime import timedelta
from enum import StrEnum

from app.adapters.database import ImplementsDatabase
from app.models import Model


class LoginPurpose(StrEnum):
    CONFIRM = "confirm"
    LOGIN = "login"


class OpenToken(Model):
    user_id: str
    email: str
    purpose: LoginPurpose
    requested_at: str


class WaitingCode(Model):
    """A mail that a waiting browser asked for and has not used."""

    token_hash: str
    code_mac: str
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
        code_mac: str | None,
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
            "nonce_hash, code_mac, created_at, expires_at) "
            "SELECT ?, u.id, ?, ?, ?, ?, app_now(), app_now_plus(?) "
            "FROM users u WHERE u.id = ?",
            (
                token_hash,
                email_hmac,
                purpose,
                nonce_hash,
                code_mac,
                lifetime.total_seconds(),
                user_id,
            ),
        )

    async def delete_all_of(self, user_id: str) -> None:
        await self._db.execute("DELETE FROM login_tokens WHERE user_id = ?", (user_id,))

    async def find_open(self, token_hash: str, *, nonce_hash: str) -> OpenToken | None:
        """A token that can still be used. It uses nothing up."""

        row = await self._db.fetch_one(
            "SELECT t.user_id, u.email, t.purpose, t.created_at "
            "FROM login_tokens t JOIN users u ON u.id = t.user_id "
            "WHERE t.token_hash = ? AND t.nonce_hash = ? AND t.used_at IS NULL "
            "AND t.expires_at > app_now() AND u.email IS NOT NULL",
            (token_hash, nonce_hash),
        )

        if row is None:
            return None

        return OpenToken(
            user_id=str(row["user_id"]),
            email=str(row["email"]),
            purpose=LoginPurpose(str(row["purpose"])),
            requested_at=str(row["created_at"]),
        )

    async def waiting(self, nonce_hash: str) -> list[WaitingCode]:
        """Those of one browser, which can have asked for more than one address."""

        rows = await self._db.fetch_all(
            "SELECT token_hash, code_mac, purpose FROM login_tokens "
            "WHERE nonce_hash = ? AND code_mac IS NOT NULL AND used_at IS NULL "
            "AND expires_at > app_now()",
            (nonce_hash,),
        )

        return [WaitingCode.model_validate(dict(row)) for row in rows]

    async def exchange(self, token_hash: str, *, for_hash: str) -> bool:
        """Puts another token in the place of the one in the mail and uses up its code.
        One statement, so of several requests with one code one gets it."""

        changed = await self._db.execute(
            "UPDATE login_tokens SET token_hash = ?, code_mac = NULL "
            "WHERE token_hash = ? AND code_mac IS NOT NULL AND used_at IS NULL "
            "AND expires_at > app_now()",
            (for_hash, token_hash),
        )

        return changed == 1

    async def use(self, token_hash: str, *, nonce_hash: str) -> bool:
        """One statement, so of several requests with one token one gets it."""

        rows = await self._db.execute_returning(
            "UPDATE login_tokens SET used_at = app_now() "
            "WHERE token_hash = ? AND nonce_hash = ? AND used_at IS NULL "
            "AND expires_at > app_now() RETURNING user_id",
            (token_hash, nonce_hash),
        )

        return len(rows) == 1
