"""Housekeeping deletes data, so its limits are tested as boundary values on the
stepped clock: 30 days for item text, 60 days for run history, one backup per day and
seven backups kept."""

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from app.models import RunStatus
from app.pipeline import maintain
from tests.fakes.adapters import make_item
from tests.fakes.world import World
from tests.integration.conftest import store


async def _finished_run(world: World, run_id: str, age: timedelta) -> None:
    started = world.clock.now() - age
    await world.ctx.runs.start(run_id, now=started)

    await world.ctx.runs.finish(
        run_id, now=started, outcome=RunStatus.SENT, detail=None, digest_id=None
    )


def _backups(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.glob("aid-*.sqlite3"))


class TestPruning:
    async def test_item_text_is_dropped_after_30_days_and_runs_after_60(
        self, world: World, tmp_path: Path
    ) -> None:
        now = world.clock.now()

        old = make_item(
            "alpha", "old", published_at=now - timedelta(days=30, seconds=1)
        )

        edge = make_item("alpha", "edge", published_at=now - timedelta(days=30))
        await store(world, [old, edge])
        await _finished_run(world, "old-run", timedelta(days=60, seconds=1))
        await _finished_run(world, "edge-run", timedelta(days=60))

        outcome = await maintain.maintain(world.ctx, backup_directory=tmp_path)

        kept_old, kept_edge = await world.ctx.items.find_by_ids([old.id, edge.id])
        assert (outcome.pruned_items, outcome.pruned_runs) == (1, 1)
        assert kept_old.text == ""
        assert kept_edge.text == edge.text
        runs = await world.ctx.runs.list_recent(limit=10)
        assert [run.id for run in runs] == ["edge-run"]

    async def test_with_nothing_old_nothing_is_pruned(
        self, world: World, tmp_path: Path
    ) -> None:
        outcome = await maintain.maintain(world.ctx, backup_directory=tmp_path)

        assert (outcome.pruned_items, outcome.pruned_runs) == (0, 0)


class TestBackups:
    async def test_the_first_run_of_a_day_writes_a_backup_that_opens(
        self, world: World, tmp_path: Path
    ) -> None:
        directory = tmp_path / "backups"

        outcome = await maintain.maintain(world.ctx, backup_directory=directory)

        assert outcome.backup == directory / "aid-2026-11-02.sqlite3"
        assert outcome.removed_backups == 0

        with sqlite3.connect(outcome.backup) as copy:
            enabled = copy.execute(
                "SELECT id FROM sources WHERE enabled = 1 ORDER BY id"
            ).fetchall()

        assert enabled == [("alpha",), ("beta",), ("gamma",)]

    async def test_a_later_run_on_the_same_day_writes_no_second_backup(
        self, world: World, tmp_path: Path
    ) -> None:
        await maintain.maintain(world.ctx, backup_directory=tmp_path)
        world.clock.advance(timedelta(hours=3))

        outcome = await maintain.maintain(world.ctx, backup_directory=tmp_path)

        assert outcome.backup is None
        assert outcome.removed_backups == 0
        assert _backups(tmp_path) == ["aid-2026-11-02.sqlite3"]

    async def test_the_next_day_gets_its_own_backup(
        self, world: World, tmp_path: Path
    ) -> None:
        await maintain.maintain(world.ctx, backup_directory=tmp_path)
        world.clock.advance(timedelta(days=1))

        outcome = await maintain.maintain(world.ctx, backup_directory=tmp_path)

        assert outcome.backup == tmp_path / "aid-2026-11-03.sqlite3"

    @pytest.mark.parametrize(("earlier", "removed"), [(5, 0), (6, 0), (7, 1), (9, 3)])
    async def test_the_seven_newest_backups_are_kept(
        self, world: World, tmp_path: Path, earlier: int, removed: int
    ) -> None:
        names = [f"aid-2026-10-{day:02d}.sqlite3" for day in range(1, earlier + 1)]

        for name in names:
            (tmp_path / name).write_bytes(b"")

        (tmp_path / "notes.txt").write_text("not a backup")

        outcome = await maintain.maintain(world.ctx, backup_directory=tmp_path)

        left = _backups(tmp_path)
        assert outcome.removed_backups == removed
        assert left == [*names[removed:], "aid-2026-11-02.sqlite3"]
        assert (tmp_path / "notes.txt").exists()
