import asyncio
from datetime import date
from datetime import timedelta
from typing import override

import pytest

from app.adapters.llm import LlmError
from app.adapters.llm import TokenCounter
from app.content.metered_llm import MeteredLlm
from app.content_figures import ContentStage
from app.pipeline.summarise import _ModelSummary
from app.repositories.llm_usage import ImplementsLlmUsageRepository
from app.result import OnSuccess
from app.result import is_error
from tests.fakes.clock import SteppingClock
from tests.fakes.content_world import PausingLlm
from tests.fakes.llm import SUMMARY
from tests.fakes.llm import Reply
from tests.fakes.world import START
from tests.instrumentation import logs


class _Usage(ImplementsLlmUsageRepository):
    def __init__(self) -> None:
        self.days: dict[date, int] = {}

    @override
    async def spent(self, day: date) -> int:
        return self.days.get(day, 0)

    @override
    async def add(self, day: date, tokens: int) -> int:
        self.days[day] = self.days.get(day, 0) + tokens

        return self.days[day]


class _Meter:
    """The meter over a provider that charges 10 tokens a call, 100 a day."""

    def __init__(self) -> None:
        self.provider = PausingLlm()
        self.provider.on(SUMMARY, self._reply)
        self.tokens = TokenCounter()
        self.usage = _Usage()
        self.clock = SteppingClock(START)

        self.llm = MeteredLlm(
            self.provider,
            tokens=self.tokens,
            usage=self.usage,
            clock=self.clock,
            daily_budget=100,
        )

        self.llm.begin_stage(ContentStage.SUMMARISE, seconds=600)

    def _reply(self, _: str) -> Reply:
        self.tokens.prompt += 10

        return {"title": "T", "summary": "S"}

    async def call(self) -> OnSuccess[_ModelSummary]:
        return await self.llm.complete_json(system="s", user="u", schema=_ModelSummary)

    async def call_times(self, count: int) -> list[OnSuccess[_ModelSummary]]:
        return [await self.call() for _ in range(count)]


async def test_a_spent_day_refuses_calls_until_the_next(
    caplog: pytest.LogCaptureFixture,
) -> None:
    meter = _Meter()

    replies = await meter.call_times(12)

    assert replies[10:] == [LlmError.BUDGET_SPENT] * 2
    assert len(meter.provider.calls) == 10
    assert meter.llm.calls == {"summarise": {"ok": 10, "budget_spent": 2}}

    assert logs.interface_record(
        caplog, "The rest of a stage goes without the model."
    ) == {"stage": "summarise", "reason": "budget_spent"}

    meter.clock.advance(timedelta(days=1))

    assert not is_error(await meter.call())

    assert meter.usage.days == {
        START.date(): 100,
        START.date() + timedelta(days=1): 10,
    }


async def test_what_other_runs_spent_counts() -> None:
    meter = _Meter()
    meter.usage.days[START.date()] = 100

    assert await meter.call() is LlmError.BUDGET_SPENT


async def test_ten_failures_in_a_row_end_the_calls_of_the_stage_only() -> None:
    meter = _Meter()
    meter.provider.fail(SUMMARY)

    await meter.call_times(15)

    assert len(meter.provider.calls) == 10

    meter.llm.begin_stage(ContentStage.REVIEW, seconds=600)
    await meter.call()

    assert len(meter.provider.calls) == 11


async def test_replies_that_do_not_fit_are_no_outage() -> None:
    meter = _Meter()
    meter.provider.fail(SUMMARY, LlmError.INVALID_RESPONSE)

    await meter.call_times(15)

    assert len(meter.provider.calls) == 15


async def test_a_refused_key_ends_the_calls_at_once() -> None:
    meter = _Meter()
    meter.provider.fail(SUMMARY, LlmError.UNAUTHORISED)

    await meter.call_times(3)

    assert len(meter.provider.calls) == 1


async def test_a_call_under_way_ends_with_the_time_of_the_stage() -> None:
    meter = _Meter()
    meter.provider.is_pausing = True
    meter.llm.begin_stage(ContentStage.SUMMARISE, seconds=0.01)

    assert await meter.call() is LlmError.OUT_OF_TIME
    assert await meter.call() is LlmError.OUT_OF_TIME
    assert len(meter.provider.calls) == 0


async def test_calls_at_once_are_charged_once_each() -> None:
    meter = _Meter()

    await asyncio.gather(*(meter.call() for _ in range(8)))

    assert meter.usage.days == {START.date(): 80}
