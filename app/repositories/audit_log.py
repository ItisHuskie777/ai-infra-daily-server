from collections.abc import Mapping
from datetime import datetime

from app.adapters.database import ImplementsDatabase
from app.repositories._common import to_iso
from app.repositories._common import to_json

_INSERT = (
    "INSERT INTO audit_log (id, actor, action, target, detail_json, created_at) "
    "VALUES (?, ?, ?, ?, ?, app_now())"
)


class AuditLogRepository:
    """The role of the service may add rows and read them, and nothing else."""

    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def add(
        self,
        entry_id: str,
        *,
        actor: str,
        action: str,
        target: str | None = None,
        detail: Mapping[str, object] | None = None,
    ) -> None:
        """`target` and `detail` MUST NOT hold an email address."""

        await self._db.execute(
            _INSERT, (entry_id, actor, action, target, to_json(dict(detail or {})))
        )

    async def add_once(
        self, entry_id: str, *, actor: str, action: str, detail: Mapping[str, object]
    ) -> bool:
        """False when there is an entry with the id. `detail` MUST NOT hold an email
        address."""

        added = await self._db.execute(
            f"{_INSERT} ON CONFLICT (id) DO NOTHING",
            (entry_id, actor, action, None, to_json(dict(detail))),
        )

        return added == 1

    async def targets_since(self, action: str, since: datetime) -> list[str]:
        rows = await self._db.fetch_all(
            "SELECT DISTINCT target FROM audit_log WHERE action = ? "
            "AND created_at >= ? AND target IS NOT NULL ORDER BY target",
            (action, to_iso(since)),
        )

        return [str(row["target"]) for row in rows]
