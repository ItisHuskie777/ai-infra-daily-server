import asyncio
import signal
from collections.abc import Callable
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from app import settings
from app.commands import content
from app.content.context import ContentContext
from app.content.run import ContentRunResult
from app.content_figures import ContentFigures
from app.content_figures import ContentOutcome
from tests.instrumentation import logs
from tests.unit.commands.test_commands import DATABASE
from tests.unit.commands.test_commands import exit_code


class _Runs:
    """Stands for the runs: gives the outcomes in turn, or raises, and after the last
    one may ask the process to stop, as the init system does."""

    def __init__(
        self, *outcomes: ContentOutcome | Exception, stops: bool = False
    ) -> None:
        self._outcomes = list(outcomes)
        self._stops = stops
        self.dry_runs: list[bool] = []

    async def run_content(
        self, _: ContentContext, *, dry_run: bool
    ) -> ContentRunResult:
        self.dry_runs.append(dry_run)
        outcome = self._outcomes.pop(0)

        if self._stops and not self._outcomes:
            signal.raise_signal(signal.SIGTERM)
            await asyncio.Event().wait()

        if isinstance(outcome, Exception):
            raise outcome

        return ContentRunResult(
            run_id="r1", figures=ContentFigures(outcome=outcome, reasons=("why",))
        )


type Install = Callable[[_Runs], None]


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch) -> Install:
    monkeypatch.setattr(settings, "DATABASE_URL", DATABASE)

    def replace(runs: _Runs) -> None:
        monkeypatch.setattr(content.content_run, "run_content", runs.run_content)

    return replace


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        (ContentOutcome.PUBLISHED, 0),
        (ContentOutcome.GATED, 0),
        (ContentOutcome.PAUSED, 0),
        (ContentOutcome.LEASE_HELD, 0),
        (ContentOutcome.DRY_RUN, 0),
        (ContentOutcome.LEASE_LOST, 1),
        (ContentOutcome.DEADLINE, 1),
        (ContentOutcome.CRASHED, 1),
    ],
)
def test_the_exit_code_of_one_run_says_whether_it_broke_off(
    install: Install,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: ContentOutcome,
    code: int,
) -> None:
    runs = _Runs(outcome)
    install(runs)

    assert exit_code(monkeypatch, ["content", "--once"]) == code

    assert capsys.readouterr().out == (
        f"{outcome}: 0 entries, 0 summaries written, 0 reused, 0 failed\n  why\n"
    )

    assert runs.dry_runs == [False]


def test_a_dry_run_is_asked_for_by_its_flag(
    install: Install, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = _Runs(ContentOutcome.DRY_RUN)
    install(runs)

    assert exit_code(monkeypatch, ["content", "--once", "--dry-run"]) == 0
    assert runs.dry_runs == [True]


def test_the_loop_goes_on_after_a_failure_and_stops_cleanly_on_sigterm(
    install: Install, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(content, "until_next_hour", lambda _: timedelta(0))

    runs = _Runs(
        ContentOutcome.PUBLISHED,
        RuntimeError("scripted"),
        ContentOutcome.PUBLISHED,
        stops=True,
    )

    install(runs)

    assert exit_code(monkeypatch, ["content"]) == 0
    assert len(runs.dry_runs) == 3

    assert (
        logs.interface_record(
            caplog, "A content run did not start; the next hour tries."
        )
        == {}
    )


def test_a_single_run_that_is_stopped_exits_as_terminated(
    install: Install, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(_Runs(ContentOutcome.PUBLISHED, stops=True))

    assert exit_code(monkeypatch, ["content", "--once"]) == 143


@pytest.mark.parametrize(("minute", "minutes"), [(0, 60), (30, 30), (59, 1)])
def test_the_next_run_starts_at_the_hour(minute: int, minutes: int) -> None:
    now = datetime(2026, 11, 2, 9, minute, tzinfo=UTC)

    assert content.until_next_hour(now) == timedelta(minutes=minutes)
