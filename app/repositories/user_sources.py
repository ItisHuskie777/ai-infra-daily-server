from app.adapters.database import ImplementsDatabase
from app.models import Model


class UserSource(Model):
    source_id: str
    name: str
    category: str
    language: str
    weight: float
    muted: bool


class UserSourceRepository:
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def list_for(self, user_id: str) -> list[UserSource]:
        """Every source in use, with the reader's choice or the neutral one."""

        rows = await self._db.fetch_all(
            "SELECT s.id, s.name, s.category, s.language, "
            "COALESCE(c.weight, 1.0) AS weight, COALESCE(c.muted, 0) AS muted "
            "FROM sources s LEFT JOIN user_sources c "
            "ON c.source_id = s.id AND c.user_id = ? "
            "WHERE s.enabled = 1 ORDER BY s.name, s.id",
            (user_id,),
        )

        return [
            UserSource(
                source_id=str(row["id"]),
                name=str(row["name"]),
                category=str(row["category"]),
                language=str(row["language"]),
                weight=float(str(row["weight"])),
                muted=bool(row["muted"]),
            )
            for row in rows
        ]

    async def weight(self, user_id: str, source_id: str) -> float:
        row = await self._db.fetch_one(
            "SELECT weight FROM user_sources WHERE user_id = ? AND source_id = ?",
            (user_id, source_id),
        )

        return 1.0 if row is None else float(str(row["weight"]))

    async def set_weight(self, user_id: str, source_id: str, weight: float) -> bool:
        """False when there is no such source."""

        changed = await self._db.execute(
            "INSERT INTO user_sources (user_id, source_id, weight) "
            "SELECT ?, s.id, CAST(? AS DOUBLE PRECISION) FROM sources s "
            "WHERE s.id = ? ON CONFLICT (user_id, source_id) "
            "DO UPDATE SET weight = excluded.weight",
            (user_id, weight, source_id),
        )

        return changed == 1

    async def set_muted(self, user_id: str, source_id: str, *, muted: bool) -> bool:
        """False when there is no such source."""

        changed = await self._db.execute(
            "INSERT INTO user_sources (user_id, source_id, muted) "
            "SELECT ?, s.id, CAST(? AS INTEGER) FROM sources s "
            "WHERE s.id = ? ON CONFLICT (user_id, source_id) "
            "DO UPDATE SET muted = excluded.muted",
            (user_id, int(muted), source_id),
        )

        return changed == 1
