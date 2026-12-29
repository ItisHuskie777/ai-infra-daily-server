from abc import ABC
from abc import abstractmethod
from collections.abc import Collection
from collections.abc import Sequence
from datetime import datetime
from typing import override

from pydantic import TypeAdapter

from app.adapters.database import ImplementsDatabase
from app.adapters.database import Row
from app.models import Model
from app.models import Source
from app.models import SourceConfig
from app.repositories._common import StoreError
from app.repositories._common import from_iso
from app.repositories._common import to_iso
from app.result import OnSuccess

_CONFIG = TypeAdapter[SourceConfig](SourceConfig)


class SourceRun(Model):
    source_id: str
    started_at: datetime
    finished_at: datetime
    ok: bool
    error: str | None
    detail: str | None
    item_count: int


class SourceRead(Model):
    """What became of one time a source was asked."""

    source_id: str
    started_at: datetime
    error: str | None


class ImplementsSourceRepository(ABC):
    @abstractmethod
    async def list_ids(self) -> list[str]:
        """Without the rest of a source: its address can contain a key, and the role of
        the API may not read that."""

    @abstractmethod
    async def list_all(self) -> list[Source]: ...

    @abstractmethod
    async def list_enabled(self) -> list[Source]: ...

    @abstractmethod
    async def find_by_id(self, source_id: str) -> OnSuccess[Source]: ...

    @abstractmethod
    async def add(self, source: Source) -> bool:
        """False when the id is taken; the stored source is left as it is."""

    @abstractmethod
    async def seed(self, sources: Sequence[Source], *, now: datetime) -> int:
        """Inserts the sources that do not exist yet and returns how many. Existing rows
        take the seed's name, category, language and config, while `enabled` and
        `weight`, the two fields an operator edits, are left as they are."""

    @abstractmethod
    async def set_enabled(
        self, source_id: str, *, enabled: bool, now: datetime
    ) -> OnSuccess[None]: ...

    @abstractmethod
    async def set_weight(
        self, source_id: str, *, weight: float, now: datetime
    ) -> OnSuccess[None]: ...

    @abstractmethod
    async def record_run(self, run: SourceRun) -> None: ...

    @abstractmethod
    async def last_reads(self, *, not_asked: str, since: datetime) -> list[SourceRead]:
        """The last two of each source, newest first. A run that ended with the error
        `not_asked` is none, and what was forgiven is left out."""

    @abstractmethod
    async def forgive(self, source_ids: Collection[str], *, now: datetime) -> None:
        """What the sources broke until now does not count against them any more."""


class SourceRepository(ImplementsSourceRepository):
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    @override
    async def list_ids(self) -> list[str]:
        rows = await self._db.fetch_all("SELECT id FROM sources ORDER BY id")

        return [str(row["id"]) for row in rows]

    @override
    async def list_all(self) -> list[Source]:
        rows = await self._db.fetch_all("SELECT * FROM sources ORDER BY id")

        return [_to_source(row) for row in rows]

    @override
    async def list_enabled(self) -> list[Source]:
        rows = await self._db.fetch_all(
            "SELECT * FROM sources WHERE enabled = 1 ORDER BY id"
        )

        return [_to_source(row) for row in rows]

    @override
    async def find_by_id(self, source_id: str) -> OnSuccess[Source]:
        row = await self._db.fetch_one(
            "SELECT * FROM sources WHERE id = ?", (source_id,)
        )

        if row is None:
            return StoreError.NOT_FOUND

        return _to_source(row)

    @override
    async def add(self, source: Source) -> bool:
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
                source.terms_reference,
            ),
        )

        return added == 1

    @override
    async def seed(self, sources: Sequence[Source], *, now: datetime) -> int:
        existing = {
            str(row["id"]) for row in await self._db.fetch_all("SELECT id FROM sources")
        }

        await self._db.execute_many(
            "INSERT INTO sources (id, name, kind, category, language, enabled, weight, "
            "config_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET name = excluded.name, kind = excluded.kind, "
            "category = excluded.category, language = excluded.language, "
            "config_json = excluded.config_json, updated_at = excluded.updated_at "
            "WHERE sources.name IS DISTINCT FROM excluded.name "
            "OR sources.kind IS DISTINCT FROM excluded.kind "
            "OR sources.category IS DISTINCT FROM excluded.category "
            "OR sources.language IS DISTINCT FROM excluded.language "
            "OR sources.config_json IS DISTINCT FROM excluded.config_json",
            [
                (
                    source.id,
                    source.name,
                    source.kind,
                    source.category,
                    source.language,
                    int(source.enabled),
                    source.weight,
                    source.config.model_dump_json(),
                    to_iso(now),
                    to_iso(now),
                )
                for source in sources
            ],
        )

        return sum(source.id not in existing for source in sources)

    @override
    async def set_enabled(
        self, source_id: str, *, enabled: bool, now: datetime
    ) -> OnSuccess[None]:
        changed = await self._db.execute(
            "UPDATE sources SET enabled = ?, updated_at = ? WHERE id = ?",
            (int(enabled), to_iso(now), source_id),
        )

        return StoreError.NOT_FOUND if changed == 0 else None

    @override
    async def set_weight(
        self, source_id: str, *, weight: float, now: datetime
    ) -> OnSuccess[None]:
        changed = await self._db.execute(
            "UPDATE sources SET weight = ?, updated_at = ? WHERE id = ?",
            (weight, to_iso(now), source_id),
        )

        return StoreError.NOT_FOUND if changed == 0 else None

    @override
    async def record_run(self, run: SourceRun) -> None:
        await self._db.execute(
            "INSERT INTO source_runs (source_id, started_at, finished_at, ok, error, "
            "detail, item_count) VALUES (?,?,?,?,?,?,?)",
            (
                run.source_id,
                to_iso(run.started_at),
                to_iso(run.finished_at),
                int(run.ok),
                run.error,
                run.detail,
                run.item_count,
            ),
        )

    @override
    async def last_reads(self, *, not_asked: str, since: datetime) -> list[SourceRead]:
        rows = await self._db.fetch_all(
            "SELECT source_id, started_at, error FROM ("
            "SELECT r.source_id, r.started_at, r.error, row_number() OVER ("
            "PARTITION BY r.source_id ORDER BY r.started_at DESC, r.id DESC) AS place "
            "FROM source_runs r JOIN sources s ON s.id = r.source_id "
            "WHERE r.started_at >= ? AND r.error IS DISTINCT FROM ? "
            "AND (s.forgiven_at IS NULL OR r.started_at > s.forgiven_at)"
            ") AS read WHERE place <= 2 ORDER BY source_id, place",
            (to_iso(since), not_asked),
        )

        return [
            SourceRead(
                source_id=str(row["source_id"]),
                started_at=from_iso(row["started_at"]),
                error=None if row["error"] is None else str(row["error"]),
            )
            for row in rows
        ]

    @override
    async def forgive(self, source_ids: Collection[str], *, now: datetime) -> None:
        await self._db.execute_many(
            "UPDATE sources SET forgiven_at = ? WHERE id = ?",
            [(to_iso(now), source_id) for source_id in sorted(source_ids)],
        )


def _to_source(row: Row) -> Source:
    return Source(
        id=str(row["id"]),
        name=str(row["name"]),
        category=str(row["category"]),
        language=str(row["language"]),
        enabled=bool(row["enabled"]),
        weight=float(str(row["weight"])),
        config=_CONFIG.validate_json(str(row["config_json"])),
        terms_reference=None
        if row["terms_reference"] is None
        else str(row["terms_reference"]),
    )
