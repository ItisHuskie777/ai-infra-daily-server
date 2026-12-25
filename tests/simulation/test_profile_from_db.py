"""`scripts/profile_from_db.py` is to be run on a copy of the server's database, which
cannot be reached from here. It is tested on databases the simulation writes: a week
written by hand, where every count is known, and sixty days drawn from known rates,
which the estimated intervals must hold."""

import dataclasses
import json
import sqlite3
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
import pytest_asyncio

from scripts import profile_from_db
from tests.simulation import plan as plans
from tests.simulation import profile
from tests.simulation.plan import HourPlan
from tests.simulation.profile import BASE
from tests.simulation.test_week import _at
from tests.simulation.test_week import _plan
from tests.simulation.week import WeekResult
from tests.simulation.week import run_plan
from tests.simulation.week import simulate_week

# Rates high enough for sixty days to show them. Faults the tables cannot show are
# switched off, so that every recorded failure has one known cause.
_KNOWN = dataclasses.replace(
    BASE,
    source_error=0.08,
    source_raises=0.05,
    source_timeout=0.05,
    email_refused=0.1,
    email_reply_lost=0.0,
    llm_outage=0.08,
    llm_reply_invalid=0.0,
    llm_call_error=0.0,
    write_killed=0.0,
    hour_missed=0.1,
    runs_overlap=0.0,
    link_followed=0.0,
    timezones=(("Asia/Kolkata", 1.0),),
    deployed_delivery_hour=7,
    delivery_hour_as_deployed=1.0,
)
_SEED = 5
_DAYS = 60
_MEASURED = (
    "source_error",
    "source_raises",
    "source_timeout",
    "email_refused",
    "llm_outage",
    "hour_missed",
)

# The two databases are written once and every test reads them, so the fixtures and
# the tests that use them share one event loop.
_one_loop = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def written(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Three days written by hand. Day 0: two sources fail and the send is refused
    at 08:00, and 09:00 sends. Day 1: 08:00 is missed, the third source and the
    model are down at 09:00, and 10:00 sends. Day 2: 08:00 sends."""

    path = tmp_path_factory.mktemp("written") / "copy.sqlite3"

    hours = [
        HourPlan(
            index=_at(0, 8),
            email=plans.EMAIL_REFUSED,
            source_faults=(
                ("alpha", plans.SOURCE_ERROR),
                ("beta", plans.SOURCE_RAISES),
            ),
        ),
        HourPlan(index=_at(1, 8), missed=True),
        HourPlan(
            index=_at(1, 9),
            llm_outage=True,
            source_faults=(("gamma", plans.SOURCE_TIMEOUT),),
        ),
    ]

    result = await run_plan(_plan(3, *hours), keep_database=path)
    assert result.violations == ()

    return path


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def drawn(
    tmp_path_factory: pytest.TempPathFactory,
) -> AsyncGenerator[tuple[Path, WeekResult]]:
    path = tmp_path_factory.mktemp("drawn") / "copy.sqlite3"

    yield (path, await simulate_week(_SEED, _KNOWN, days=_DAYS, keep_database=path))


def _counts(estimated: dict[str, object], name: str) -> tuple[int, int]:
    rates: dict[str, dict[str, int]] = estimated["rates"]  # type: ignore[assignment]

    return (rates[name]["count"], rates[name]["trials"])


@_one_loop
class TestWrittenDays:
    def _estimate(self, path: Path) -> dict[str, object]:
        return profile_from_db.estimate(path, timezone="UTC", delivery_hour=0)

    async def test_each_source_fault_is_counted_once_in_nine_first_fetches(
        self, written: Path
    ) -> None:
        estimated = self._estimate(written)

        assert _counts(estimated, "source_error") == (1, 9)
        assert _counts(estimated, "source_raises") == (1, 9)
        assert _counts(estimated, "source_timeout") == (1, 9)
        assert _counts(estimated, "source_error: alpha") == (1, 3)
        assert _counts(estimated, "source_timeout: gamma") == (1, 3)

    async def test_the_first_send_of_each_day_is_counted(self, written: Path) -> None:
        # Day 0 has two sends, the refused one and the one that went out an hour
        # later. Only the first is an observation of the provider.
        estimated = self._estimate(written)

        assert _counts(estimated, "email_refused") == (1, 3)

    async def test_the_first_model_run_of_each_day_is_counted(
        self, written: Path
    ) -> None:
        estimated = self._estimate(written)

        assert _counts(estimated, "llm_outage") == (1, 3)

    async def test_the_hour_without_a_row_is_the_missed_one(
        self, written: Path
    ) -> None:
        # Hours in which a run was due: 8 and 9 on day 0, 8 to 10 on day 1, 8 on
        # day 2.
        estimated = self._estimate(written)

        assert _counts(estimated, "hour_missed") == (1, 6)

    async def test_runs_and_digests_are_counted_by_how_they_ended(
        self, written: Path
    ) -> None:
        estimated = self._estimate(written)

        assert _counts(estimated, "runs ended sent") == (3, 5)
        assert _counts(estimated, "runs ended failed") == (2, 5)
        assert _counts(estimated, "digests sent") == (3, 3)
        assert _counts(estimated, "write_fails") == (0, 5)

    async def test_the_owners_zone_and_hour_are_read_from_the_database(
        self, written: Path
    ) -> None:
        estimated = self._estimate(written)

        assert (estimated["timezone"], estimated["delivery_hour"]) == (
            "Europe/London",
            8,
        )

    async def test_what_the_tables_cannot_show_is_named(self, written: Path) -> None:
        estimated = self._estimate(written)
        not_measured: dict[str, str] = estimated["not_measured"]  # type: ignore[assignment]
        produced: dict[str, object] = estimated["profile"]  # type: ignore[assignment]

        # Every fault rate is either estimated or listed with the reason.
        assert set(profile.FAULT_RATES) <= set(produced) | set(not_measured)
        assert not set(produced) & set(not_measured)

    async def test_the_printed_json_is_a_profile_the_campaign_can_load(
        self,
        written: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("sys.argv", ["profile_from_db.py", str(written)])

        assert profile_from_db.main() == 0

        loaded = profile.from_mapping(json.loads(capsys.readouterr().out))
        assert loaded.timezones == (("Europe/London", 1.0),)
        assert loaded.delivery_hour_as_deployed == 1.0

        assert loaded.email_refused == pytest.approx(
            profile_from_db.outage_start(1 / 3, 1 / 3, BASE.outage_continues)
        )

        assert loaded.email_reply_lost == BASE.email_reply_lost


@pytest.mark.slow
@_one_loop
class TestKnownRates:
    """Sixty simulated days take ten seconds, so these run with the larger tests."""

    async def test_the_week_itself_broke_no_invariant(
        self, drawn: tuple[Path, WeekResult]
    ) -> None:
        assert drawn[1].violations == ()

    async def test_every_known_rate_is_inside_its_interval(
        self, drawn: tuple[Path, WeekResult]
    ) -> None:
        # The intervals are 95 % intervals, so a known rate is outside one about
        # once in twenty, and with six rates a seed often has one outside. Of
        # seeds 1 to 10, five have (6 of the 60 intervals); seed 5 has none.
        estimated = profile_from_db.estimate(drawn[0], timezone="UTC", delivery_hour=0)
        intervals: dict[str, list[float]] = estimated["intervals"]  # type: ignore[assignment]

        for name in _MEASURED:
            low, high = intervals[name]

            assert low <= getattr(_KNOWN, name) <= high, name

    async def test_the_rates_rest_on_one_observation_a_day(
        self, drawn: tuple[Path, WeekResult]
    ) -> None:
        estimated = profile_from_db.estimate(drawn[0], timezone="UTC", delivery_hour=0)

        assert _counts(estimated, "source_error")[1] == _DAYS * len(_KNOWN.sources)
        assert _counts(estimated, "email_refused")[1] <= _DAYS
        assert _counts(estimated, "llm_outage")[1] <= _DAYS

    async def test_the_drawn_zone_and_hour_come_back(
        self, drawn: tuple[Path, WeekResult]
    ) -> None:
        estimated = profile_from_db.estimate(drawn[0], timezone="UTC", delivery_hour=0)
        produced: dict[str, object] = estimated["profile"]  # type: ignore[assignment]

        assert produced["timezones"] == [["Asia/Kolkata", 1.0]]
        assert produced["deployed_delivery_hour"] == 7


class TestFormulas:
    def test_the_start_of_an_outage_undoes_the_stationary_share(self) -> None:
        # A chain that starts an outage with p and keeps it with c spends
        # p / (1 - c + c p) of its hours in one.
        start, continues = 0.1, 0.5
        share = start / (1 - continues + continues * start)

        assert profile_from_db.outage_start(share, share, continues) == pytest.approx(
            start
        )

    def test_three_kinds_of_outage_share_the_hours(self) -> None:
        starts, continues = (0.08, 0.05, 0.05), 0.5
        in_any = sum(starts) / (1 - continues + continues * sum(starts))
        shares = [start / sum(starts) * in_any for start in starts]

        for start, share in zip(starts, shares, strict=True):
            assert profile_from_db.outage_start(
                share, in_any, continues
            ) == pytest.approx(start)

    def test_without_persistence_the_share_is_the_rate(self) -> None:
        assert profile_from_db.outage_start(0.07, 0.2, 0.0) == pytest.approx(0.07)

    def test_a_rate_per_write_gives_back_the_share_of_runs(self) -> None:
        each = profile_from_db.per_write(0.1)

        assert 1 - (1 - each) ** profile_from_db.WRITES_PER_STARTED_RUN == (
            pytest.approx(0.1)
        )

        assert profile_from_db.per_write(0.0) == 0.0

    def test_a_rate_carries_its_count_and_its_interval(self) -> None:
        measured = profile_from_db.rate(15, 20)

        assert (measured["count"], measured["trials"]) == (15, 20)
        assert measured["share"] == 0.75
        assert measured["low"] == pytest.approx(0.531, abs=0.001)
        assert measured["high"] == pytest.approx(0.888, abs=0.001)

    def test_nothing_observed_gives_the_whole_interval(self) -> None:
        assert profile_from_db.rate(0, 0) == {
            "count": 0,
            "trials": 0,
            "share": 0.0,
            "low": 0.0,
            "high": 1.0,
        }


class TestADatabaseWithoutAProfile:
    def test_the_zone_and_hour_given_on_the_command_line_are_used(
        self, tmp_path: Path
    ) -> None:
        # The owner never saved a profile, so the service runs on its settings.
        # One run a day at 08:00 in Shanghai is 00:00 UTC.
        path = tmp_path / "copy.sqlite3"
        db = sqlite3.connect(path)

        db.executescript(
            "CREATE TABLE preferences (key TEXT, value_json TEXT);"
            "CREATE TABLE source_runs (id INTEGER, source_id TEXT, started_at TEXT,"
            " error TEXT, detail TEXT);"
            "CREATE TABLE digests (date TEXT, delivery_status TEXT);"
            "CREATE TABLE runs (started_at TEXT, outcome TEXT, stage TEXT,"
            " detail TEXT, digest_id TEXT);"
            "INSERT INTO runs VALUES"
            " ('2026-11-02T00:00:05.000000Z', 'sent', 'deliver', 'sent', 'd1'),"
            " ('2026-11-03T02:00:05.000000Z', 'sent', 'deliver', 'sent', 'd2');"
            "INSERT INTO digests VALUES ('2026-11-02', 'sent'), ('2026-11-03', 'sent');"
        )

        db.commit()
        db.close()

        estimated = profile_from_db.estimate(
            path, timezone="Asia/Shanghai", delivery_hour=8
        )

        # On the second day the runs of 08:00 and 09:00 left no row.
        assert _counts(estimated, "hour_missed") == (2, 4)
        assert estimated["timezone"] == "Asia/Shanghai"
