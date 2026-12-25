from app.adapters.database import ImplementsDatabase
from app.models import Source


class OperatorSourceRepository:
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def add(self, source: Source, *, terms_reference: str | None) -> bool:
        """False when the id is taken; the stored source is left as it is."""

        added = await self._db.execute(
            "INSERT INTO sources (id, name, kind, category, language, enabled, weight, "
            "config_json, terms_reference, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, app_now(), app_now()) "
            "ON CONFLICT (id) DO NOTHING",
            (
                source.id,
                source.name,
                source.kind,
                source.category,
                source.language,
                int(source.enabled),
                source.weight,
                source.config.model_dump_json(),
                terms_reference,
            ),
        )

        return added == 1
