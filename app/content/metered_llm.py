import asyncio
from collections import Counter
from datetime import UTC
from datetime import date
from typing import override

import pydantic

from app import logging
from app.adapters.clock import ImplementsClock
from app.adapters.llm import ImplementsLlm
from app.adapters.llm import LlmError
from app.adapters.llm import TokenCounter
from app.content_figures import ContentStage
from app.repositories.llm_usage import ImplementsLlmUsageRepository
from app.result import OnSuccess
from app.result import is_error

logger = logging.get_logger(__name__)

# In an outage every call waits for its timeouts; after this many in a row the rest of
# the stage does without the model.
_FAILURES_UNTIL_GIVING_UP = 10


class MeteredLlm(ImplementsLlm):
    """The model within the limits of a content run: the tokens of the day over all
    runs, and the time of the stage. Past a limit a call is answered with an error at
    once, and each stage falls back as it does when the provider fails."""

    def __init__(
        self,
        inner: ImplementsLlm,
        *,
        tokens: TokenCounter,
        usage: ImplementsLlmUsageRepository,
        clock: ImplementsClock,
        daily_budget: int,
    ) -> None:
        """`tokens` is the counter that `inner` adds to."""

        self._inner = inner
        self._tokens = tokens
        self._usage = usage
        self._clock = clock
        self._daily_budget = daily_budget
        self._stage = ""
        self._ends_at: float | None = None
        self._failures = 0
        self._was_refused = False
        self._day: date | None = None
        self._spent = 0
        self._stored = 0
        self._storing = asyncio.Lock()
        self._calls: dict[str, Counter[str]] = {}

    @property
    def calls(self) -> dict[str, dict[str, int]]:
        return {stage: dict(counts) for stage, counts in self._calls.items()}

    @property
    def tokens(self) -> dict[str, int]:
        return {"prompt": self._tokens.prompt, "completion": self._tokens.completion}

    def begin_stage(self, stage: ContentStage, *, seconds: float) -> None:
        self._stage = stage.value
        self._ends_at = asyncio.get_running_loop().time() + seconds
        self._failures = 0
        self._was_refused = False

    @property
    def refusal(self) -> LlmError | None:
        """Why the next call would not reach the provider, if it would not."""

        if self._ends_at is not None and (
            asyncio.get_running_loop().time() >= self._ends_at
        ):
            return LlmError.OUT_OF_TIME

        if self._failures >= _FAILURES_UNTIL_GIVING_UP:
            return LlmError.NETWORK

        return LlmError.BUDGET_SPENT if self._spent >= self._daily_budget else None

    async def refuse(self) -> LlmError | None:
        """As `refusal`, for the caller that then leaves the call out: it is counted and
        logged as if it had been made."""

        await self._look_up_the_day()
        reason = self.refusal

        if reason is not None:
            self._note_refusal(reason)

        return reason

    @override
    async def complete_json[M: pydantic.BaseModel](
        self,
        *,
        system: str,
        user: str,
        schema: type[M],
        temperature: float = 0.2,
    ) -> OnSuccess[M]:
        refused = await self.refuse()

        if refused is not None:
            return refused

        reply: OnSuccess[M]

        try:
            async with asyncio.timeout_at(self._ends_at):
                reply = await self._inner.complete_json(
                    system=system, user=user, schema=schema, temperature=temperature
                )
        except TimeoutError:
            reply = LlmError.OUT_OF_TIME

        await self.store_usage()
        self._note(reply)

        return reply

    async def store_usage(self) -> None:
        """Adds what was charged since the last time to the total of the day."""

        async with self._storing:
            fresh = self._tokens.total - self._stored

            if fresh > 0:
                today = self._today()
                self._spent = await self._usage.add(today, fresh)
                self._day = today
                self._stored += fresh

    def _today(self) -> date:
        return self._clock.now().astimezone(UTC).date()

    async def _look_up_the_day(self) -> None:
        async with self._storing:
            today = self._today()

            if self._day != today:
                self._spent = await self._usage.spent(today)
                self._day = today

    def _note(self, reply: object) -> None:
        failed = is_error(reply)
        self._count("failed" if failed else "ok")

        if reply is LlmError.UNAUTHORISED:
            self._failures = _FAILURES_UNTIL_GIVING_UP
        elif failed and reply is not LlmError.INVALID_RESPONSE:
            self._failures += 1
        else:
            self._failures = 0

    def _note_refusal(self, reason: LlmError) -> None:
        if reason is LlmError.BUDGET_SPENT:
            self._count("budget_spent")

        if self._was_refused:
            return

        self._was_refused = True

        logger.warning(
            "The rest of a stage goes without the model.",
            extra={"stage": self._stage, "reason": str(reason)},
        )

    def _count(self, outcome: str) -> None:
        self._calls.setdefault(self._stage, Counter())[outcome] += 1
