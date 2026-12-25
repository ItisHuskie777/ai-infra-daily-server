"""The distribution a simulated week is drawn from, as data.

Every number here is an assumption unless its comment says otherwise. The server has
run for days, not years, so no record is long enough to estimate a rate from;
`scripts/profile_from_db.py` prints the measured rates from a copy of the server's
database in the form `load` reads, so the campaign can be rerun under them.

A rate is a probability per hourly run unless its comment gives another unit. The
bound that `scripts/simulate.py` prints holds for weeks drawn from the profile it was
run with, and for no other."""

import dataclasses
import json
from dataclasses import dataclass
from pathlib import Path

# The largest probability a rate is raised to in the sensitivity runs.
RATE_CAP = 0.5


@dataclass(frozen=True, slots=True)
class FaultProfile:
    # Sources, per source and hour. One state per source: a fault that held in the
    # last hour holds in this one with probability `outage_continues`; otherwise a new
    # one starts with the three probabilities below.
    # Assumption. A feed that answers 429 or 403, or a page that no longer parses:
    # the adapter returns an error value.
    source_error: float = 0.02
    # Assumption. A fault inside an adapter that it does not turn into a value.
    source_raises: float = 0.01
    # Assumption. The source does not answer within its deadline.
    source_timeout: float = 0.01
    # Assumption. An outage of an external system (a source, the email provider, the
    # model provider) that held last hour holds this hour with this probability, so
    # outages last two hours on average. Independent hours would make three failed
    # attempts in a row far rarer than a real outage makes them.
    outage_continues: float = 0.5

    # Email, per hour; at most one send is made per run.
    # Assumption. The provider refuses or cannot be reached. Starts an outage.
    email_refused: float = 0.01
    # Assumption, a fifth of the refusals. The provider accepts the message and its
    # answer is lost. Does not start an outage.
    email_reply_lost: float = 0.002

    # Model provider.
    # Assumption, per hour. Every call of the run fails. Starts an outage.
    llm_outage: float = 0.01
    # Assumption, per call. One reply fails its schema after the adapter's retries.
    llm_reply_invalid: float = 0.01
    # Assumption, per call. One call fails with a network error.
    llm_call_error: float = 0.005

    # Database, per write. A run that sends makes about 40 writes and a skipped one
    # 3, so a week has about 800. Assumptions for a local SQLite file: a write that
    # raises (disk full, file locked), a run cancelled at a write (SIGTERM at a
    # deploy), and the process dying at a write (kill -9, power, out of memory).
    write_fails: float = 1e-4
    write_cancelled: float = 2e-5
    write_killed: float = 5e-5

    # Clock, per hour.
    # Assumption. The scheduler does not start the run (host down, deploy).
    hour_missed: float = 0.005
    # Assumption. Two runs start at the same moment (the scheduler and a command).
    runs_overlap: float = 0.005
    # Assumption. A run starts up to this many seconds after the hour.
    jitter_seconds: int = 90

    # News.
    # Scaled down for cost. The service reads 60 sources and about 2,000 items a run
    # (QA1); the rules checked here do not depend on the volume,
    # and three sources keep a week under two seconds.
    sources: tuple[str, ...] = ("alpha", "beta", "gamma")
    # Assumption. New items per source and day, arriving at any hour (Poisson).
    items_per_source_per_day: float = 2.0
    # Assumption. The share of new items that report a story of the last two days.
    story_repeated: float = 0.2
    # A feed shows its newest items, so a fetch returns earlier items again. This is
    # how many it shows.
    feed_length: int = 8

    # Owner, per hour: one link of the newest delivered digest is followed.
    # Assumption, about one link every two days.
    link_followed: float = 0.02
    # Assumption. Which link, as weights: a quiz answer from the email itself, or
    # "more", "less" and "mute" signed as the full layout signs them.
    link_weights: tuple[tuple[str, float], ...] = (
        ("quiz", 0.6),
        ("more", 0.2),
        ("less", 0.15),
        ("mute", 0.05),
    )

    # The week.
    # The owner lives in Europe/London, the zone of `tests/test.env`. The others are
    # assumptions that add whole and half hour offsets either side of UTC and other
    # clock-change dates.
    timezones: tuple[tuple[str, float], ...] = (
        ("Europe/London", 0.7),
        ("Asia/Shanghai", 0.1),
        ("America/New_York", 0.1),
        ("Asia/Kolkata", 0.05),
        ("Pacific/Auckland", 0.05),
    )
    # The delivery hour is the deployed one (8 in `tests/test.env`) with this
    # probability, and otherwise any hour of the day. Assumption.
    deployed_delivery_hour: int = 8
    delivery_hour_as_deployed: float = 0.5
    # The week starts on one of the 52 Mondays of this year, each equally likely, so
    # the two London clock-change weeks (29 March, 25 October) come up at their
    # natural share of 2 in 52.
    year: int = 2026

    def times_ten(self, field: str) -> FaultProfile:
        """This profile with one rate ten times higher, capped at `RATE_CAP`."""

        raised = min(RATE_CAP, float(getattr(self, field)) * 10)

        return dataclasses.replace(self, **{field: raised})


BASE = FaultProfile()
# The rates the sensitivity runs raise, one at a time and all together.
FAULT_RATES = (
    "source_error",
    "source_raises",
    "source_timeout",
    "email_refused",
    "email_reply_lost",
    "llm_outage",
    "llm_reply_invalid",
    "llm_call_error",
    "write_fails",
    "write_cancelled",
    "write_killed",
    "hour_missed",
    "runs_overlap",
)


def all_times_ten(profile: FaultProfile) -> FaultProfile:
    for field in FAULT_RATES:
        profile = profile.times_ten(field)

    return profile


def variants(profile: FaultProfile) -> dict[str, FaultProfile]:
    """The profiles of the sensitivity runs, by name."""

    return {
        "base": profile,
        **{f"{field} x10": profile.times_ten(field) for field in FAULT_RATES},
        "all x10": all_times_ten(profile),
    }


def _frozen(value: object) -> object:
    """JSON has lists where the profile has tuples."""

    if isinstance(value, list):
        return tuple(_frozen(entry) for entry in value)

    return value


def from_mapping(values: dict[str, object], base: FaultProfile = BASE) -> FaultProfile:
    """A profile with the named rates replaced. `values` is either a flat mapping of
    field to value or the output of `scripts/profile_from_db.py`, which holds that
    mapping under `profile`. A field the mapping leaves out keeps its assumption."""

    # The other keys of that output (the counts, the intervals) are for the reader.
    chosen = values.get("profile", values)
    assert isinstance(chosen, dict)
    known = {field.name for field in dataclasses.fields(FaultProfile)}
    unknown = sorted(set(chosen) - known)
    assert not unknown, f"not fields of the profile: {unknown}"

    return dataclasses.replace(
        base, **{name: _frozen(value) for name, value in chosen.items()}
    )


def load(path: Path) -> FaultProfile:
    return from_mapping(json.loads(path.read_text(encoding="utf-8")))


def as_mapping(profile: FaultProfile) -> dict[str, object]:
    return dataclasses.asdict(profile)
