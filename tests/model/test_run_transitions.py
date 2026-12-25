"""Tests derived from model M2, the record of one run.

The transitions and transition pairs are executed against `RunRepository`. The second
half follows real pipeline runs and checks that the stages a run sets are a prefix of
the thirteen stages in order and that the row ends in the state the model allows."""

import pytest

from app.models import RunStatus
from tests.fakes.database import InjectedFault
from tests.fakes.llm import SUMMARY
from tests.fakes.world import World
from tests.model.drivers import RunRecordDriver
from tests.model.walking import follow
from tests.models import run_record
from tests.models import walks
from tests.models.walks import Walk

pytestmark = pytest.mark.model("run_record")


@pytest.mark.parametrize(
    "walk", walks.transition_walks(run_record.MODEL), ids=lambda walk: walk.label
)
async def test_transition(world: World, walk: Walk) -> None:
    await follow(RunRecordDriver(world), walk)


@pytest.mark.parametrize(
    "walk", walks.transition_pairs(run_record.MODEL), ids=lambda walk: walk.label
)
async def test_transition_pair(world: World, walk: Walk) -> None:
    await follow(RunRecordDriver(world), walk)


async def test_the_stage_a_run_enters_is_stored(world: World) -> None:
    driver = RunRecordDriver(world)
    await driver.apply(run_record.START)

    assert await driver.stage() == "started"

    for stage in run_record.STAGES:
        assert await driver.apply(run_record.ADVANCE) == stage
        assert await driver.stage() == stage


class StageLog:
    """Wraps the run repository of a world and keeps every stage a run sets."""

    def __init__(self, world: World) -> None:
        self.stages: list[str] = []
        self._world = world
        self._set_stage = world.ctx.runs.set_stage

    async def _recording(self, run_id: str, stage: str) -> None:
        self.stages.append(stage)
        await self._set_stage(run_id, stage)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(self._world.ctx.runs, "set_stage", self._recording)


async def _last_run(world: World) -> tuple[str, str | None]:
    record = (await world.ctx.runs.list_recent(limit=1))[0]

    return record.stage, None if record.outcome is None else record.outcome.value


class TestStagesOfARealRun:
    async def test_a_sent_run_goes_through_all_thirteen_stages_in_order(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = StageLog(world)
        log.install(monkeypatch)
        world.new_items("alpha", 2)

        outcome = await world.run()

        assert outcome.status is RunStatus.SENT
        assert tuple(log.stages) == run_record.STAGES
        assert await _last_run(world) == ("deliver", run_record.SENT)

    async def test_a_dry_run_stops_after_compose(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = StageLog(world)
        log.install(monkeypatch)
        world.new_items("alpha", 2)

        await world.run(dry_run=True)

        assert tuple(log.stages) == run_record.STAGES[:11]
        assert await _last_run(world) == ("compose", run_record.DRY_RUN)

    async def test_a_run_with_nothing_new_stops_after_originals(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = StageLog(world)
        log.install(monkeypatch)

        outcome = await world.run()

        assert outcome.reason == "nothing new to send"
        assert tuple(log.stages) == run_record.STAGES[:9]
        assert await _last_run(world) == ("originals", run_record.SKIPPED)

    async def test_a_run_whose_summaries_all_fail_stops_at_summarise(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = StageLog(world)
        log.install(monkeypatch)
        world.new_items("alpha", 2)
        world.llm.fail(SUMMARY)

        await world.run()

        assert tuple(log.stages) == run_record.STAGES[:10]
        assert await _last_run(world) == ("summarise", run_record.FAILED)

    async def test_a_run_skipped_by_the_schedule_leaves_no_record(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        await world.run()

        skipped = await world.run()

        assert skipped.status is RunStatus.SKIPPED
        assert len(await world.ctx.runs.list_recent(limit=10)) == 1

    @pytest.mark.parametrize("stage_index", range(len(run_record.STAGES)))
    async def test_a_crash_in_any_stage_is_recorded_at_that_stage(
        self, world: World, monkeypatch: pytest.MonkeyPatch, stage_index: int
    ) -> None:
        """The write that enters stage n+1 fails, so the run dies in stage n; for the
        last stage the write that records the send fails."""

        log = StageLog(world)
        log.install(monkeypatch)
        world.new_items("alpha", 2)
        crashed_in = run_record.STAGES[stage_index]
        set_stage = world.ctx.runs.set_stage

        async def failing(run_id: str, stage: str) -> None:
            if log.stages and log.stages[-1] == crashed_in and stage != crashed_in:
                raise InjectedFault(f"cannot leave {crashed_in}")

            await set_stage(run_id, stage)

        if crashed_in == "deliver":
            world.database.fail_at(await _writes_until_send_is_recorded(world))
        else:
            monkeypatch.setattr(world.ctx.runs, "set_stage", failing)

        with pytest.raises(InjectedFault):
            await world.run()

        assert await _last_run(world) == (crashed_in, run_record.CRASHED)
        assert tuple(log.stages) == run_record.STAGES[: stage_index + 1]


async def _writes_until_send_is_recorded(world: World) -> int:
    """Counts the writes of an identical run in a second world: the last write before
    the run is closed is the one that records the send."""

    from tests.fakes.world import build_world  # noqa: PLC0415

    twin = await build_world()
    twin.new_items("alpha", 2)
    await twin.run()
    writes = twin.database.writes
    await twin.close()

    # The last three writes are: record the send, close the run, release the lease.
    return writes - 2
