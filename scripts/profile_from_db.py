"""Estimates the fault rates of `tests/simulation/profile.py` from a copy of the
service's SQLite database and prints them as JSON that `scripts/simulate.py --profile`
reads.

    uv run python scripts/profile_from_db.py aid-copy.sqlite3 \
        > reports/simulation/profile-measured.json

The database records what the service saw, which is less than what happened, so three
kinds of statement come out:

- `rates`: a count, the number of trials it is out of, the share, and the 95 % Wilson
  interval of the share. One entry per source and fault, and one per profile rate that
  can be measured.
- `profile`: the measured shares turned into the fields of the profile, and under
  `intervals` the two ends of each share's interval turned the same way. A share of
  hours in an outage is turned into the probability that an outage starts, using the
  profile's assumption about how long one lasts.
- `not_measured`: the profile rates the tables cannot show, each with the reason. They
  keep their assumed values.

For the sources, the email provider and the model only the first fetch, send or model
run of each local day is counted. A run that fails is tried again an hour later, when
the same outage often still holds, so later attempts of a day are not independent
observations and would count one outage several times.

Only the standard library and the two modules named in the imports are used, so the
script needs no settings and can run on a copy anywhere."""

import argparse
import contextlib
import json
import sqlite3
import sys
from collections import Counter
from collections import defaultdict
from datetime import date
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from scripts import stats
from tests.simulation.profile import BASE

# Writes a simulated run makes once it has a row in `runs`: the mean over the
# first 40 weeks of the base profile is 40.7 and the median 41. A crashed run is
# one whose write failed, so the share of crashed runs is turned into a probability
# per write with it.
WRITES_PER_STARTED_RUN = 41
_ATTEMPTS = 3
_FAILED = ("failed", "crashed", "abandoned")
_REACHED_THE_MODEL = ("summarise", "compose", "persist", "deliver")
_NOT_MEASURED = {
    "email_reply_lost": (
        "a send the provider accepted and then failed to confirm is recorded like a "
        "refused one; it is counted in email_refused"
    ),
    "llm_reply_invalid": "single failed model calls are logged, not stored",
    "llm_call_error": "single failed model calls are logged, not stored",
    "runs_overlap": "a run refused the lease leaves no row",
    "outage_continues": (
        "the tables hold about one fetch and one send a day, so how long an outage "
        "lasts within a day cannot be seen"
    ),
}


def rate(count: int, trials: int) -> dict[str, float | int]:
    low, high = stats.wilson_interval(count, trials)

    return {
        "count": count,
        "trials": trials,
        "share": count / trials if trials else 0.0,
        "low": low,
        "high": high,
    }


def outage_start(share: float, all_shares: float, continues: float) -> float:
    """The probability that an outage of one kind starts in an hour, from the share
    of hours spent in it. In the profile's chain an outage that held last hour holds
    with probability c, and otherwise one of kind k starts with p_k, so the share of
    hours in kind k is s_k = c s_k + (1 - c S) p_k, with S the share in any outage."""

    return share * (1 - continues) / (1 - continues * all_shares)


def per_write(share_of_runs: float) -> float:
    """The probability per write that makes that share of started runs end so."""

    return float(1 - (1 - share_of_runs) ** (1 / WRITES_PER_STARTED_RUN))


def _source_fault(error: object, detail: object) -> str | None:
    """How `fetch_all` records the three faults of the profile: a deadline, an
    exception (both `fetch_failed`, with a detail), or an error value."""

    if error is None:
        return None

    if detail == "deadline":
        return "source_timeout"

    if error == "fetch_failed" and detail is not None:
        return "source_raises"

    return "source_error"


def _local_day(started_at: object, zone: ZoneInfo) -> date:
    return datetime.fromisoformat(str(started_at)).astimezone(zone).date()


def source_rates(
    db: sqlite3.Connection, zone: ZoneInfo
) -> dict[str, dict[str, float | int]]:
    """Per source and fault, and each fault over all sources, from the first fetch
    of each source on each local day."""

    fetches: Counter[str] = Counter()
    faults: Counter[tuple[str, str]] = Counter()
    seen: set[tuple[str, date]] = set()

    for source, started_at, error, detail in db.execute(
        "SELECT source_id, started_at, error, detail FROM source_runs "
        "ORDER BY started_at, id"
    ):
        first_of_day = (source, _local_day(started_at, zone))

        if first_of_day in seen:
            continue

        seen.add(first_of_day)
        fetches[source] += 1
        fault = _source_fault(error, detail)

        if fault is not None:
            faults[(source, fault)] += 1

    rates: dict[str, dict[str, float | int]] = {}

    for fault in ("source_error", "source_raises", "source_timeout"):
        total = sum(count for (_source, kind), count in faults.items() if kind == fault)
        rates[fault] = rate(total, sum(fetches.values()))

        for source in sorted(fetches):
            if faults[(source, fault)] > 0:
                rates[f"{fault}: {source}"] = rate(
                    faults[(source, fault)], fetches[source]
                )

    return rates


def run_rates(
    db: sqlite3.Connection, zone: ZoneInfo
) -> dict[str, dict[str, float | int]]:
    """Runs by outcome, and the shares the profile is built from. The email and
    model shares count the first send and the first model run of each local day."""

    outcomes: Counter[str] = Counter()
    sends: dict[date, bool] = {}
    model_runs: dict[date, bool] = {}

    for started_at, outcome, stage, detail, digest_id in db.execute(
        "SELECT started_at, outcome, stage, detail, digest_id FROM runs "
        "ORDER BY started_at, rowid"
    ):
        day = _local_day(started_at, zone)
        outcomes[str(outcome)] += 1
        send_failed = outcome == "failed" and digest_id is not None

        if outcome == "sent" or send_failed:
            sends.setdefault(day, send_failed)

        if stage in _REACHED_THE_MODEL:
            model_runs.setdefault(
                day, outcome == "failed" and detail == "all_summaries_failed"
            )

    started = sum(outcomes.values())

    return {
        **{
            f"runs ended {outcome}": rate(count, started)
            for outcome, count in sorted(outcomes.items())
        },
        "email_refused": rate(sum(sends.values()), len(sends)),
        "llm_outage": rate(sum(model_runs.values()), len(model_runs)),
        "write_fails": rate(outcomes["crashed"], started),
        "write_cancelled": rate(outcomes["cancelled"], started),
        "write_killed": rate(outcomes["abandoned"], started),
    }


def digest_rates(db: sqlite3.Connection) -> dict[str, dict[str, float | int]]:
    statuses = Counter(
        str(status) for (status,) in db.execute("SELECT delivery_status FROM digests")
    )

    built = sum(statuses.values())

    return {
        f"digests {status}": rate(count, built)
        for status, count in sorted(statuses.items())
    }


def _last_hour_expected(records: list[tuple[int, str]], *, sent: bool) -> int:
    """The last hour of a day in which the scheduler still had something to start:
    the hour of the run that sent, or of the third that failed, else the last of
    the day. A day whose digest went out and whose run was not recorded as sent (its
    last write failed) ends at its last row."""

    failed = 0

    for hour, outcome in sorted(records):
        failed += outcome in _FAILED

        if outcome == "sent" or failed == _ATTEMPTS:
            return hour

    return max(hour for hour, _outcome in records) if sent and records else 23


def missed_hours(
    db: sqlite3.Connection, zone: ZoneInfo, delivery_hour: int
) -> dict[str, float | int]:
    """Hours from the delivery hour on in which a run was due and none left a row.
    A run that starts leaves a row from the delivery hour until the digest is sent
    or three runs have failed, so an hour without one in that span was missed (or
    refused the lease, which the tables cannot tell apart)."""

    days: dict[date, list[tuple[int, str]]] = defaultdict(list)

    sent = {
        str(day)
        for (day,) in db.execute(
            "SELECT date FROM digests WHERE delivery_status = 'sent'"
        )
    }

    for started_at, outcome in db.execute("SELECT started_at, outcome FROM runs"):
        local = datetime.fromisoformat(str(started_at)).astimezone(zone)

        if local.hour >= delivery_hour:
            days[local.date()].append((local.hour, str(outcome)))

    if not days:
        return rate(0, 0)

    first, last = min(days), max(days)
    missed = trials = 0

    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        records = days.get(day, [])
        seen = {hour for hour, _outcome in records}
        start = min(seen) if day == first else delivery_hour
        end = _last_hour_expected(records, sent=day.isoformat() in sent)

        if day == last:
            end = max(seen)

        expected = range(start, end + 1)
        trials += len(expected)
        missed += sum(hour not in seen for hour in expected)

    return rate(missed, trials)


def stored_profile(db: sqlite3.Connection) -> tuple[str, int] | None:
    """The owner's time zone and delivery hour, when they were ever saved."""

    row = db.execute(
        "SELECT value_json FROM preferences WHERE key = 'profile'"
    ).fetchone()

    if row is None:
        return None

    stored = json.loads(row[0])

    return (str(stored["timezone"]), int(stored["delivery_hour"]))


def _as_profile(rates: dict[str, dict[str, float | int]], end: str) -> dict[str, float]:
    """The measured shares, or one end of their intervals, as profile fields."""

    continues = BASE.outage_continues
    sources = ("source_error", "source_raises", "source_timeout")
    in_any = sum(float(rates[name]["share"]) for name in sources)

    fields = {
        name: outage_start(float(rates[name][end]), in_any, continues)
        for name in sources
    }

    for name in ("email_refused", "llm_outage"):
        share = float(rates[name][end])
        fields[name] = outage_start(share, share, continues)

    for name in ("write_fails", "write_cancelled", "write_killed"):
        fields[name] = per_write(float(rates[name][end]))

    fields["hour_missed"] = float(rates["hour_missed"][end])

    return fields


def estimate(path: Path, *, timezone: str, delivery_hour: int) -> dict[str, object]:
    """Everything the script prints, from the database at `path`. The time zone and
    delivery hour are used when the database holds none."""

    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        timezone, delivery_hour = stored_profile(db) or (timezone, delivery_hour)
        zone = ZoneInfo(timezone)

        rates = {
            **source_rates(db, zone),
            **run_rates(db, zone),
            **digest_rates(db),
            "hour_missed": missed_hours(db, zone, delivery_hour),
        }

    low, high = _as_profile(rates, "low"), _as_profile(rates, "high")

    return {
        "database": path.name,
        "timezone": timezone,
        "delivery_hour": delivery_hour,
        "rates": rates,
        "profile": {
            **_as_profile(rates, "share"),
            "timezones": [[timezone, 1.0]],
            "deployed_delivery_hour": delivery_hour,
            "delivery_hour_as_deployed": 1.0,
        },
        "intervals": {name: [low[name], high[name]] for name in low},
        "not_measured": _NOT_MEASURED,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("database", type=Path, help="a copy of the SQLite file")

    parser.add_argument(
        "--timezone",
        default=BASE.timezones[0][0],
        help="used when the database holds no profile",
    )

    parser.add_argument(
        "--delivery-hour", type=int, default=BASE.deployed_delivery_hour
    )

    arguments = parser.parse_args()

    estimated = estimate(
        arguments.database,
        timezone=arguments.timezone,
        delivery_hour=arguments.delivery_hour,
    )

    print(json.dumps(estimated, indent=1))  # noqa: T201

    return 0


if __name__ == "__main__":
    sys.exit(main())
