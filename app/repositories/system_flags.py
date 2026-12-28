from abc import ABC
from abc import abstractmethod
from datetime import datetime
from enum import StrEnum
from typing import override

from app.adapters.database import ImplementsDatabase
from app.models import Model
from app.repositories._common import from_iso
from app.repositories._common import to_iso


class SystemFlag(StrEnum):
    DELIVERY_PAUSED = "delivery_paused"
    PUBLISH_PAUSED = "publish_paused"
    SIGNUP_PAUSED = "signup_paused"


class SystemFlagState(Model):
    flag: SystemFlag
    is_set: bool
    # None while nobody has ever changed the flag.
    updated_at: datetime | None
    updated_by: str | None


class ImplementsSystemFlagRepository(ABC):
    @abstractmethod
    async def is_set(self, flag: SystemFlag) -> bool: ...

    @abstractmethod
    async def list_all(self) -> list[SystemFlagState]:
        """Every flag there is, the ones never changed included."""

    @abstractmethod
    async def change(self, flag: SystemFlag, *, is_set: bool, actor: str) -> None: ...

    @abstractmethod
    async def set_unless_changed(self, seen: SystemFlagState, *, actor: str) -> bool:
        """Sets a flag that was clear when it was seen. False when somebody has changed
        it since: another worker, or an operator, whose word counts."""


class SystemFlagRepository(ImplementsSystemFlagRepository):
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    @override
    async def is_set(self, flag: SystemFlag) -> bool:
        row = await self._db.fetch_one(
            "SELECT value FROM system_flags WHERE name = ?", (flag,)
        )

        return row is not None and bool(row["value"])

    @override
    async def list_all(self) -> list[SystemFlagState]:
        rows = await self._db.fetch_all(
            "SELECT name, value, updated_at, updated_by FROM system_flags"
        )

        stored = {str(row["name"]): row for row in rows}
        states: list[SystemFlagState] = []

        for flag in SystemFlag:
            row = stored.get(flag)

            states.append(
                SystemFlagState(
                    flag=flag,
                    is_set=row is not None and bool(row["value"]),
                    updated_at=None if row is None else from_iso(row["updated_at"]),
                    updated_by=None if row is None else str(row["updated_by"]),
                )
            )

        return states

    @override
    async def change(self, flag: SystemFlag, *, is_set: bool, actor: str) -> None:
        await self._db.execute(
            "INSERT INTO system_flags (name, value, updated_at, updated_by) "
            "VALUES (?, ?, app_now(), ?) "
            "ON CONFLICT (name) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
            (flag, int(is_set), actor),
        )

    @override
    async def set_unless_changed(self, seen: SystemFlagState, *, actor: str) -> bool:
        changed = await self._db.execute(
            "INSERT INTO system_flags (name, value, updated_at, updated_by) "
            "VALUES (?, 1, app_now(), ?) "
            "ON CONFLICT (name) DO UPDATE SET value = 1, "
            "updated_at = excluded.updated_at, updated_by = excluded.updated_by "
            "WHERE system_flags.value = 0 AND system_flags.updated_at = ?",
            (
                seen.flag,
                actor,
                "" if seen.updated_at is None else to_iso(seen.updated_at),
            ),
        )

        return changed == 1
