from datetime import datetime
from datetime import timedelta

from app.adapters.database import ImplementsDatabase
from app.models import Model
from app.repositories.users import User
from app.repositories.users import to_user
from app.timestamps import to_iso

IDLE = timedelta(days=14)
LIFETIME = timedelta(days=30)
# Export and deletion need a login no older than this.
RECENT = timedelta(minutes=15)
_TOUCH_INTERVAL = timedelta(minutes=10)


class Session(Model):
    token_hash: str
    user: User
    # The login is recent enough for an export or a deletion.
    is_recent: bool
    # `last_seen_at` is old enough to be written again.
    is_stale: bool


class SessionRepository:
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def add(
        self,
        token_hash: str,
        *,
        user_id: str,
        authenticated_at: datetime | None,
        lifetime: timedelta = LIFETIME,
    ) -> None:
        """Without `authenticated_at` the session allows no export and no deletion."""

        await self._db.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at, "
            "last_seen_at, authenticated_at) "
            "VALUES (?, ?, app_now(), app_now_plus(?), app_now(), ?)",
            (
                token_hash,
                user_id,
                lifetime.total_seconds(),
                None if authenticated_at is None else to_iso(authenticated_at),
            ),
        )

    async def find(
        self, token_hash: str, *, max_age: timedelta = LIFETIME
    ) -> Session | None:
        """None too when the session has ended or its user may not sign in. `max_age`
        also ends a session that was given a longer life before a change of the
        configuration."""

        row = await self._db.fetch_one(
            "SELECT s.authenticated_at > app_now_plus(?) AS is_recent, "
            "s.last_seen_at < app_now_plus(?) AS is_stale, "
            "u.id, u.email, u.status, u.timezone, u.delivery_hour, u.digest_style, "
            "u.interests_json, u.interests_version, u.canary, u.language, "
            "u.created_at "
            "FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ? AND s.expires_at > app_now() "
            "AND s.last_seen_at > app_now_plus(?) "
            "AND s.created_at > app_now_plus(?) "
            "AND u.status IN ('active', 'unsubscribed')",
            (
                -RECENT.total_seconds(),
                -_TOUCH_INTERVAL.total_seconds(),
                token_hash,
                -IDLE.total_seconds(),
                -max_age.total_seconds(),
            ),
        )

        if row is None:
            return None

        return Session(
            token_hash=token_hash,
            user=to_user(row),
            is_recent=bool(row["is_recent"]),
            is_stale=bool(row["is_stale"]),
        )

    async def touch(self, token_hash: str) -> None:
        await self._db.execute(
            "UPDATE sessions SET last_seen_at = app_now() WHERE token_hash = ?",
            (token_hash,),
        )

    async def delete(self, token_hash: str) -> None:
        await self._db.execute(
            "DELETE FROM sessions WHERE token_hash = ?", (token_hash,)
        )

    async def delete_all_of(self, user_id: str) -> int:
        return await self._db.execute(
            "DELETE FROM sessions WHERE user_id = ?", (user_id,)
        )
