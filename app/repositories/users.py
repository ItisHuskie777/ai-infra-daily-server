from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum

from app.adapters.database import ImplementsDatabase
from app.adapters.database import Row
from app.models import DigestStyle
from app.models import Interests
from app.models import Model
from app.models import ReaderLanguage
from app.repositories._common import StoreError
from app.repositories._common import from_iso
from app.repositories._common import placeholders
from app.result import OnSuccess

_COLUMNS = (
    "id, email, status, timezone, delivery_hour, digest_style, interests_json, "
    "interests_version, canary, language, created_at"
)


class UserStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    UNSUBSCRIBED = "unsubscribed"
    SUSPENDED = "suspended"
    DELETED = "deleted"


class User(Model):
    id: str
    # None once the account is deleted.
    email: str | None
    status: UserStatus
    timezone: str
    delivery_hour: int
    digest_style: DigestStyle
    interests: Interests
    interests_version: int
    canary: bool
    language: ReaderLanguage
    created_at: datetime


class Preferences(Model):
    timezone: str
    delivery_hour: int
    digest_style: DigestStyle
    interests: Interests
    # None keeps the one that is stored.
    language: ReaderLanguage | None = None


def to_user(row: Row) -> User:
    return User(
        id=str(row["id"]),
        email=None if row["email"] is None else str(row["email"]),
        status=UserStatus(str(row["status"])),
        timezone=str(row["timezone"]),
        delivery_hour=int(str(row["delivery_hour"])),
        digest_style=DigestStyle(str(row["digest_style"])),
        interests=Interests.model_validate_json(str(row["interests_json"])),
        interests_version=int(str(row["interests_version"])),
        canary=bool(row["canary"]),
        language=ReaderLanguage(str(row["language"])),
        created_at=from_iso(row["created_at"]),
    )


class UserRepository:
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def add_pending(
        self,
        user_id: str,
        *,
        email: str,
        timezone: str,
        delivery_hour: int,
        jitter_slot: int,
        language: ReaderLanguage = ReaderLanguage.EN,
    ) -> None:
        """Changes nothing when the address has a user already."""

        await self._db.execute(
            "INSERT INTO users (id, email, status, timezone, delivery_hour, "
            "digest_style, jitter_slot, language, created_at, updated_at) "
            "VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, app_now(), app_now()) "
            "ON CONFLICT (email) DO NOTHING",
            (
                user_id,
                email,
                timezone,
                delivery_hour,
                DigestStyle.BALANCED,
                jitter_slot,
                language,
            ),
        )

    async def find_by_email(self, email: str) -> User | None:
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM users WHERE email = ?",  # nosec B608
            (email,),
        )

        return None if row is None else to_user(row)

    async def find_by_id(self, user_id: str) -> User | None:
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM users WHERE id = ?",  # nosec B608
            (user_id,),
        )

        return None if row is None else to_user(row)

    async def lock(self, user_id: str) -> User | None:
        """The row as it is, held until the `atomic` block ends. Whatever reads a user
        in order to write calls this first, so two of them never act on one state."""

        rows = await self._db.execute_returning(
            "UPDATE users SET updated_at = updated_at "  # nosec B608
            f"WHERE id = ? RETURNING {_COLUMNS}",
            (user_id,),
        )

        return to_user(rows[0]) if rows else None

    async def set_schedule(
        self,
        user_id: str,
        *,
        timezone: str,
        delivery_hour: int,
        language: ReaderLanguage,
    ) -> None:
        """What a reader chooses while subscribing. A preference page that somebody who
        comes back still has open is out of date afterwards."""

        await self._db.execute(
            "UPDATE users SET timezone = ?, delivery_hour = ?, language = ?, "
            "interests_version = interests_version "
            "+ CASE WHEN status = 'pending' THEN 0 ELSE 1 END, "
            "updated_at = app_now() WHERE id = ?",
            (timezone, delivery_hour, language, user_id),
        )

    async def activate(self, user_id: str) -> None:
        await self._db.execute(
            "UPDATE users SET status = 'active', soft_bounces = 0, "
            "verified_at = COALESCE(verified_at, app_now()), updated_at = app_now() "
            "WHERE id = ? AND status IN ('pending', 'unsubscribed')",
            (user_id,),
        )

    async def save_preferences(
        self, user_id: str, preferences: Preferences, *, version: int
    ) -> OnSuccess[None]:
        """`CONFLICT` when the stored version is no longer `version`."""

        changed = await self._db.execute(
            "UPDATE users SET timezone = ?, delivery_hour = ?, digest_style = ?, "
            "interests_json = ?, language = COALESCE(?, language), "
            "interests_version = interests_version + 1, "
            "updated_at = app_now() WHERE id = ? AND interests_version = ?",
            (
                preferences.timezone,
                preferences.delivery_hour,
                preferences.digest_style,
                preferences.interests.model_dump_json(),
                preferences.language,
                user_id,
                version,
            ),
        )

        return StoreError.CONFLICT if changed == 0 else None

    async def change_status(
        self, user_id: str, status: UserStatus, *, only_from: Sequence[UserStatus]
    ) -> bool:
        changed = await self._db.execute(
            "UPDATE users SET status = ?, updated_at = app_now() "  # nosec B608
            f"WHERE id = ? AND status IN ({placeholders(len(only_from))})",
            (status, user_id, *only_from),
        )

        return changed == 1

    async def change_email(self, user_id: str, email: str) -> bool:
        """False when somebody has the address."""

        changed = await self._db.execute(
            "UPDATE users SET email = ?, soft_bounces = 0, updated_at = app_now() "
            "WHERE id = ? AND NOT EXISTS (SELECT 1 FROM users WHERE email = ?)",
            (email, user_id, email),
        )

        return changed == 1

    async def set_canary(self, user_id: str, *, canary: bool) -> None:
        await self._db.execute(
            "UPDATE users SET canary = ?, updated_at = app_now() WHERE id = ?",
            (int(canary), user_id),
        )

    async def count_soft_bounce(self, user_id: str) -> int:
        """How many there are in a row now."""

        rows = await self._db.execute_returning(
            "UPDATE users SET soft_bounces = soft_bounces + 1 WHERE id = ? "
            "RETURNING soft_bounces",
            (user_id,),
        )

        return int(str(rows[0]["soft_bounces"])) if rows else 0

    async def clear_soft_bounces(self, user_id: str) -> bool:
        """False when there were none."""

        changed = await self._db.execute(
            "UPDATE users SET soft_bounces = 0 WHERE id = ? AND soft_bounces > 0",
            (user_id,),
        )

        return changed == 1
