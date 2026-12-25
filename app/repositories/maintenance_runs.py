from app.adapters.database import ImplementsDatabase
from app.models import Model

_KIND = "maintain"


class ApprovedRun(Model):
    # In UTC.
    day: str
    detail: str


class MaintenanceRunRepository:
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def start(self, run_id: str) -> None:
        """MUST run under the lease. Also ends the runs a killed process left open."""

        await self._db.execute(
            "UPDATE runs SET finished_at = app_now(), outcome = 'abandoned' "
            "WHERE kind = ? AND finished_at IS NULL",
            (_KIND,),
        )

        await self._db.execute(
            "INSERT INTO runs (id, kind, started_at, stage) "
            "VALUES (?, ?, app_now(), 'started')",
            (run_id, _KIND),
        )

    async def set_stage(self, run_id: str, stage: str) -> None:
        await self._db.execute(
            "UPDATE runs SET stage = ? WHERE id = ? AND finished_at IS NULL",
            (stage, run_id),
        )

    async def finish(self, run_id: str, *, outcome: str, detail: str) -> None:
        await self._db.execute(
            "UPDATE runs SET finished_at = app_now(), outcome = ?, detail = ? "
            "WHERE id = ? AND finished_at IS NULL",
            (outcome, detail, run_id),
        )

    async def list_approved_content_runs(self) -> list[ApprovedRun]:
        """The content runs that name an approval to use cookies, the oldest first."""

        rows = await self._db.fetch_all(
            "SELECT started_at, detail FROM runs WHERE kind = 'content' "
            'AND detail LIKE \'%"cookie_approval":"%\' ORDER BY started_at, id'
        )

        return [
            ApprovedRun(day=str(row["started_at"])[:10], detail=str(row["detail"]))
            for row in rows
        ]
