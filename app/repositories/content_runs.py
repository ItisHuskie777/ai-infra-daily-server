from abc import ABC
from abc import abstractmethod
from typing import override

from app.adapters.database import ImplementsDatabase
from app.content_figures import ContentFigures
from app.content_figures import ContentRunStatus

_KIND = "content"


class ImplementsContentRunRepository(ABC):
    @abstractmethod
    async def start(self, run_id: str) -> None: ...

    @abstractmethod
    async def set_stage(self, run_id: str, stage: str) -> None: ...

    @abstractmethod
    async def finish(
        self, run_id: str, figures: ContentFigures, *, edition_id: str | None
    ) -> None:
        """Changes nothing once the run has an end of its own. The holder that takes
        over a lease records the run before it as abandoned, dead or not; one that is
        alive replaces that here, and counts as finished now."""

    @abstractmethod
    async def record_skipped(self, run_id: str, figures: ContentFigures) -> None:
        """A run that ended before it could start."""

    @abstractmethod
    async def abandon_unfinished(self) -> int:
        """Ends the runs a killed process left open. MUST run under the lease."""


class ContentRunRepository(ImplementsContentRunRepository):
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    @override
    async def start(self, run_id: str) -> None:
        await self._db.execute(
            "INSERT INTO runs (id, kind, started_at, stage) "
            "VALUES (?, ?, app_now(), 'started')",
            (run_id, _KIND),
        )

    @override
    async def set_stage(self, run_id: str, stage: str) -> None:
        await self._db.execute(
            "UPDATE runs SET stage = ? WHERE id = ? AND finished_at IS NULL",
            (stage, run_id),
        )

    @override
    async def finish(
        self, run_id: str, figures: ContentFigures, *, edition_id: str | None
    ) -> None:
        await self._db.execute(
            "UPDATE runs SET finished_at = app_now(), outcome = ?, detail = ?, "
            "edition_id = ? WHERE id = ? AND (finished_at IS NULL OR outcome = ?)",
            (
                figures.outcome.status,
                figures.model_dump_json(),
                edition_id,
                run_id,
                ContentRunStatus.ABANDONED,
            ),
        )

    @override
    async def record_skipped(self, run_id: str, figures: ContentFigures) -> None:
        await self._db.execute(
            "INSERT INTO runs (id, kind, started_at, finished_at, stage, outcome, "
            "detail) VALUES (?, ?, app_now(), app_now(), 'started', ?, ?)",
            (run_id, _KIND, figures.outcome.status, figures.model_dump_json()),
        )

    @override
    async def abandon_unfinished(self) -> int:
        return await self._db.execute(
            "UPDATE runs SET finished_at = app_now(), outcome = ? "
            "WHERE kind = ? AND finished_at IS NULL",
            (ContentRunStatus.ABANDONED, _KIND),
        )
