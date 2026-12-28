"""The daily run as a whole: its lease, its steps and its record."""

import asyncio
import logging
from datetime import datetime
from datetime import timedelta
from types import MappingProxyType

import pytest

from app import settings
from app.maintenance import keywords
from app.maintenance import run
from app.maintenance.batches import Batches
from app.maintenance.context import MaintenanceContext
from app.maintenance.run import MaintenanceFigures
from app.maintenance.run import MaintenanceOutcome
from app.maintenance.run import Work
from tests.fakes import rows
from tests.fakes.rows import ago
from tests.fakes.rows import left
from tests.instrumentation import logs


async def _last_run(ctx: MaintenanceContext) -> dict[str, object]:
    found = await ctx.database.fetch_one(
        "SELECT outcome, stage, detail, finished_at FROM runs "
        "WHERE kind = 'maintain' ORDER BY started_at DESC, id DESC LIMIT 1"
    )

    assert found is not None

    return dict(found)


def _replace(monkeypatch: pytest.MonkeyPatch, name: str, work: Work) -> None:
    monkeypatch.setattr(run, "STEPS", MappingProxyType({**run.STEPS, name: work}))


class TestRun:
    async def test_a_run_leaves_a_record_with_a_count_for_each_step(
        self, ctx: MaintenanceContext, caplog: pytest.LogCaptureFixture
    ) -> None:
        await rows.add(ctx.database, "audit_log", id="old", at=ago(days=401))

        with caplog.at_level(logging.INFO):
            figures = await run.run_maintenance(ctx)

        record = await _last_run(ctx)
        ended = [r for r in caplog.records if r.message == "Maintenance step ended."]
        assert record["outcome"] == "succeeded"
        assert MaintenanceFigures.model_validate_json(str(record["detail"])) == figures
        assert list(figures.steps) == list(run.STEPS)
        assert figures.steps["audit_log"].rows == 1
        assert [vars(r)["step"] for r in ended] == list(run.STEPS)
        assert vars(ended[-1])["rows"] == 1

    async def test_a_second_run_finds_nothing_left(
        self, ctx: MaintenanceContext
    ) -> None:
        await rows.add(ctx.database, "audit_log", id="old", at=ago(days=401))
        await run.run_maintenance(ctx)

        again = await run.run_maintenance(ctx)

        assert again.outcome is MaintenanceOutcome.SUCCEEDED
        assert sum(step.rows for step in again.steps.values()) == 0

    async def test_a_run_does_nothing_while_another_has_the_lease(
        self, ctx: MaintenanceContext
    ) -> None:
        await rows.add(ctx.database, "audit_log", id="old", at=ago(days=401))

        await ctx.leases.acquire(
            run.LEASE, holder="other", duration=timedelta(minutes=1)
        )

        figures = await run.run_maintenance(ctx)

        assert figures.outcome is MaintenanceOutcome.LEASE_HELD
        assert await left(ctx.database, "audit_log") == ["old"]
        assert await left(ctx.database, "runs") == []

    async def test_a_step_that_fails_does_not_stop_the_others(
        self,
        ctx: MaintenanceContext,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        async def fail(_: MaintenanceContext, __: datetime, batches: Batches) -> None:
            await ctx.database.execute("SELECT 'private words' FROM no_such_table")

        _replace(monkeypatch, "users", fail)
        await rows.add(ctx.database, "audit_log", id="old", at=ago(days=401))

        figures = await run.run_maintenance(ctx)

        assert figures.outcome is MaintenanceOutcome.FAILED
        assert [n for n, step in figures.steps.items() if not step.is_done] == ["users"]
        assert await left(ctx.database, "audit_log") == []
        assert (await _last_run(ctx))["outcome"] == "failed"
        failed = logs.interface_record(caplog, "Maintenance step failed.")
        assert failed["step"] == "users"
        assert "private words" not in str(failed)

    async def test_a_cancelled_run_gives_the_lease_back_and_says_so(
        self,
        ctx: MaintenanceContext,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        started = asyncio.Event()

        async def wait(_: MaintenanceContext, __: datetime, ___: Batches) -> None:
            started.set()
            await asyncio.Event().wait()

        _replace(monkeypatch, "users", wait)
        task = asyncio.create_task(run.run_maintenance(ctx))
        await started.wait()

        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        logs.interface_record(caplog, "The maintenance run was cancelled.")
        record = await _last_run(ctx)
        assert (record["outcome"], record["stage"]) == ("cancelled", "users")

        lease = await ctx.leases.acquire(
            run.LEASE, holder="next", duration=timedelta(minutes=1)
        )

        assert not isinstance(lease, str)

    async def test_the_record_of_a_killed_run_is_ended_by_the_next(
        self, ctx: MaintenanceContext
    ) -> None:
        await rows.add(
            ctx.database,
            "runs",
            id="killed",
            kind="maintain",
            outcome=None,
            finished_at=None,
        )

        await run.run_maintenance(ctx)

        killed = await ctx.database.fetch_one(
            "SELECT outcome FROM runs WHERE id = 'killed'"
        )

        assert killed == {"outcome": "abandoned"}


class TestBatches:
    async def test_batches_go_on_until_one_is_not_full(self) -> None:
        found = [2, 2, 1, 2]
        batches = Batches(lambda: False)

        async def batch(limit: int) -> int:
            assert limit == 2

            return found.pop(0)

        await batches.drain(batch, size=2)

        assert (batches.rows, found) == (5, [2])

    async def test_a_lost_lease_stops_the_work_between_two_batches(self) -> None:
        batches = Batches(lambda: batches.rows >= 4)

        async def batch(limit: int) -> int:
            return limit

        await batches.drain(batch, size=2)

        assert batches.rows == 4


class TestKeywords:
    @pytest.fixture(autouse=True)
    def few(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "POOL_KEYWORD_MIN_USERS", 3)

    async def _recount(self, ctx: MaintenanceContext) -> list[tuple[object, object]]:
        figures = await run.run_maintenance(ctx)
        assert figures.steps["pool_keywords"].is_done

        found = await ctx.database.fetch_all(
            "SELECT keyword, users FROM pool_keywords ORDER BY users DESC, keyword"
        )

        return [(row["keyword"], row["users"]) for row in found]

    async def _add_readers(
        self, ctx: MaintenanceContext, *interests: str, status: str = "active"
    ) -> None:
        for index, words in enumerate(interests):
            await rows.add(
                ctx.database,
                "users",
                id=f"{status}-{index}",
                status=status,
                interests_json=words,
            )

    async def test_only_words_that_enough_readers_share_are_stored(
        self, ctx: MaintenanceContext, caplog: pytest.LogCaptureFixture
    ) -> None:
        await self._add_readers(
            ctx,
            '{"keywords_include": ["CUDA", " cuda ", "secret-project"]}',
            '{"keywords_include": ["cuda", "secret-project"]}',
            '{"topics": ["Cuda"], "keywords_exclude": ["vllm"]}',
            '{"topics": ["vllm"], "keywords_include": ["vllm", ""]}',
            '{"keywords_include": ["vllm"], "blocked_sources": ["alpha"]}',
        )

        # Those who get no digest do not count.
        await self._add_readers(
            ctx, '{"keywords_include": ["vllm"]}', status="unsubscribed"
        )

        with caplog.at_level(logging.DEBUG):
            assert await self._recount(ctx) == [("cuda", 3)]

        assert "secret-project" not in str([vars(r) for r in caplog.records])
        assert "secret-project" not in str(await _last_run(ctx))

    async def test_a_new_count_takes_the_place_of_the_old_one(
        self, ctx: MaintenanceContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await ctx.keywords.replace([("dropped", 9), ("cuda", 9)])
        monkeypatch.setattr(settings, "POOL_KEYWORDS_MAX", 2)
        words = '{"keywords_include": ["cuda", "rdma", "tpu"]}'
        await self._add_readers(ctx, words, words, words, '{"topics": ["tpu"]}')

        assert await self._recount(ctx) == [("tpu", 4), ("cuda", 3)]

    async def test_a_count_that_was_interrupted_leaves_the_old_one(
        self, ctx: MaintenanceContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(keywords, "_PAGE", 3)
        await ctx.keywords.replace([("rdma", 9)])
        cuda = '{"topics": ["cuda"]}'
        rdma = '{"topics": ["rdma"]}'
        await self._add_readers(ctx, cuda, cuda, cuda, rdma, rdma, rdma)
        stops = iter([False, True])
        batches = Batches(lambda: next(stops))

        await keywords.recount(ctx, await ctx.database.now(), batches)

        found = await ctx.database.fetch_all("SELECT keyword, users FROM pool_keywords")
        assert found == [{"keyword": "rdma", "users": 9}]
        assert batches.rows == 0

    @pytest.mark.parametrize("damaged", ["", "[]", '{"topics": 5}', "{"])
    async def test_a_damaged_row_costs_only_its_own_words(
        self, damaged: str, ctx: MaintenanceContext
    ) -> None:
        words = '{"topics": ["cuda"]}'
        await self._add_readers(ctx, words, damaged, words, words)

        assert await self._recount(ctx) == [("cuda", 3)]


class TestApprovals:
    async def test_an_approval_is_recorded_once_for_each_day_and_text(
        self, ctx: MaintenanceContext
    ) -> None:
        def detail(approval: str) -> str:
            return f'{{"outcome":"published","cookie_approval":{approval}}}'

        for name, day, text in (
            ("a", "2026-12-20", detail('"ops 1"')),
            ("b", "2026-12-20", detail('"ops 1"')),
            ("c", "2026-12-20", detail('"ops 2, ann@example.org"')),
            ("d", "2026-12-21", detail('"ops 1"')),
            ("e", "2026-12-21", detail("null")),
            ("f", "2026-12-21", '{"cookie_approval":"cut'),
        ):
            await rows.add(
                ctx.database, "runs", id=name, detail=text, at=f"{day}T06:00:00.000000Z"
            )

        first = await run.run_maintenance(ctx)
        second = await run.run_maintenance(ctx)

        found = await ctx.database.fetch_all(
            "SELECT detail_json FROM audit_log WHERE action = 'content.cookie_sources' "
            "AND actor = 'aid maintain' ORDER BY detail_json"
        )

        assert first.steps["cookie_approvals"].rows == 3
        assert second.steps["cookie_approvals"].rows == 0
        texts = [str(row["detail_json"]) for row in found]
        assert len(texts) == 3
        assert "ann@example.org" not in str(texts)
        assert "ops 2, [address]" in str(texts)
