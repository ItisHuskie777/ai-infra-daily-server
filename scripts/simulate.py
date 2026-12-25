"""Runs simulated weeks in several processes and writes what they found to
`reports/simulation/` (`reports/` is not tracked).

    # The campaign: weeks 0 to 2,999 under the base profile.
    uv run --env-file tests/test.env python scripts/simulate.py --weeks 3000

    # The sensitivity runs: 300 weeks for each fault rate times ten, and for all.
    uv run --env-file tests/test.env python scripts/simulate.py --sensitivity \
        --weeks 300

    # The campaign under rates measured by `scripts/profile_from_db.py`.
    uv run --env-file tests/test.env python scripts/simulate.py --weeks 3000 \
        --profile reports/simulation/profile-measured.json --name measured

    # One week again, with the hours of its plan that carry a fault.
    uv run --env-file tests/test.env python scripts/simulate.py --replay 1234

A week is `tests.simulation.week.simulate_week(seed, profile)`: a function of its seed
and the profile, so every number written here can be made again, and two weeks share
nothing. The statistics are in `scripts/stats.py`."""

import argparse
import asyncio
import dataclasses
import functools
import json
import logging
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from scripts import stats
from tests.models import delivery
from tests.models import lease
from tests.models import run_record
from tests.models import walks
from tests.simulation import plan as plans
from tests.simulation import profile as profiles
from tests.simulation.profile import FaultProfile
from tests.simulation.week import simulate_week

_REPORTS = Path(__file__).resolve().parent.parent / "reports" / "simulation"
_MODELS = (lease.MODEL, run_record.MODEL, delivery.MODEL)
_YEAR = 52
_WEEK = timedelta(days=7)

type Week = dict[str, object]


def _quiet() -> None:
    """The service logs every failed run, and most of what a week draws is a
    failure. The log of a campaign would be read by nobody."""

    logging.disable(logging.CRITICAL)


def _one_week(profile: FaultProfile, seed: int) -> Week:
    return dataclasses.asdict(asyncio.run(simulate_week(seed, profile)))


def run_weeks(
    profile: FaultProfile, seeds: range, *, processes: int
) -> tuple[list[Week], float]:
    """The weeks in seed order, and the seconds it took."""

    started = time.perf_counter()

    with ProcessPoolExecutor(max_workers=processes, initializer=_quiet) as pool:
        weeks = list(
            pool.map(functools.partial(_one_week, profile), seeds, chunksize=4)
        )

    return (weeks, time.perf_counter() - started)


def _total(weeks: list[Week], field: str) -> Counter[str]:
    total: Counter[str] = Counter()

    for week in weeks:
        total.update(week[field])  # type: ignore[call-overload]  # A mapping of counts.

    return total


def _sum(weeks: list[Week], field: str) -> int:
    return sum(int(str(week[field])) for week in weeks)


def _has_clock_change(week: Week) -> bool:
    zone = ZoneInfo(str(week["timezone"]))
    start = datetime.fromisoformat(str(week["start"]))
    local = start.astimezone(zone)
    next_monday = (local + _WEEK).replace(tzinfo=zone)

    return next_monday - start != _WEEK


def _percent(share: float) -> str:
    return f"{share:.4%}"


def bound_lines(failed: int, weeks: int) -> list[str]:
    """The frequentist bound and the Bayesian statements beside it."""

    exact = stats.clopper_pearson_upper(failed, weeks)

    lines = [
        "| Statement | Value |",
        "| --- | --- |",
        f"| Weeks, and weeks that broke an invariant | {weeks:,} and {failed} |",
        "| Exact one-sided 95 % upper bound on the probability that a week breaks "
        f"one (Clopper-Pearson) | {_percent(exact)} |",
    ]

    if failed == 0:
        lines.append(f"| Rule of three, 3 / n | {_percent(3 / weeks)} |")

    for name, prior in (
        ("uniform prior, Beta(1, 1)", stats.UNIFORM_PRIOR),
        ("Jeffreys prior, Beta(0.5, 0.5)", stats.JEFFREYS_PRIOR),
    ):
        upper = stats.posterior_upper(failed, weeks, prior=prior)
        one = stats.probability_failure_free(failed, weeks, 1, prior=prior)
        year = stats.probability_failure_free(failed, weeks, _YEAR, prior=prior)

        lines.extend(
            [
                f"| 95 % upper credible bound, {name} | {_percent(upper)} |",
                f"| Probability that the next week breaks none, {name} "
                f"| {_percent(one)} |",
                f"| Probability that the next {_YEAR} weeks break none, {name} "
                f"| {year:.2%} |",
            ]
        )

    return lines


def coverage_lines(transitions: Counter[str], pairs: Counter[str]) -> list[str]:
    """Which transitions and pairs of M1 to M3 the weeks executed."""

    lines = [
        "| Model | Transitions | Executed by the weeks | Pairs "
        "| Executed by the weeks |",
        "| --- | --- | --- | --- | --- |",
    ]

    missing: list[str] = []

    for model in _MODELS:
        wanted = {f"{model.name} :: {step.label}" for step in model.transitions}

        wanted_pairs = {
            f"{model.name} :: {first} :: {second}"
            for first, second in walks.pair_labels(model)
        }

        done = wanted & set(transitions)
        done_pairs = wanted_pairs & set(pairs)
        missing.extend(sorted(wanted - done))

        lines.append(
            f"| {model.name} | {len(wanted)} | {len(done)} "
            f"({len(done) / len(wanted):.0%}) | {len(wanted_pairs)} | "
            f"{len(done_pairs)} ({len(done_pairs) / len(wanted_pairs):.0%}) |"
        )

    lines.extend(["", "Transitions no week executed:", ""])
    lines.extend(f"- {label}" for label in missing)

    return lines


def _table(counts: Counter[str], header: str) -> list[str]:
    if not counts:
        return ["None."]

    return [
        f"| {header} | Count |",
        "| --- | --- |",
        *(f"| {name} | {count:,} |" for name, count in sorted(counts.items())),
    ]


def _fault_table(drawn: Counter[str], met: Counter[str]) -> list[str]:
    return [
        "| Fault | In the plans | Met by a run |",
        "| --- | --- | --- |",
        *(
            f"| {name} | {drawn[name]:,} | {met[name]:,} |"
            for name in sorted(set(drawn) | set(met))
        ),
    ]


def _violation_lines(weeks: list[Week]) -> list[str]:
    lines: list[str] = []

    for week in weeks:
        found: list[dict[str, object]] = week["violations"]  # type: ignore[assignment]

        if found:
            first = found[0]

            lines.append(
                f"- seed {week['seed']}, hour {first['hour']}, {first['rule']}: "
                f"{first['detail']} ({len(found)} in the week)"
            )

    return lines or ["None."]


def availability(weeks: list[Week]) -> tuple[int, int, float, float]:
    """Days counted, days without a digest, and the 95 % Wilson interval of the
    share of days with one."""

    days = _sum(weeks, "days")
    without = sum(_total(weeks, "days_without_digest").values())
    low, high = stats.wilson_interval(days - without, days)

    return (days, without, low, high)


def summary(
    name: str,
    profile: FaultProfile,
    weeks: list[Week],
    *,
    seconds: float,
    processes: int,
    coverage: tuple[Counter[str], Counter[str]],
) -> str:
    failed = sum(1 for week in weeks if week["violations"])
    disagreements = sum(len(week["model_disagreements"]) for week in weeks)  # type: ignore[arg-type]
    hours = _sum(weeks, "hours_run")
    outcomes = _total(weeks, "outcomes")
    days, without, low, high = availability(weeks)
    zones = Counter(str(week["timezone"]) for week in weeks)
    changes = sum(_has_clock_change(week) for week in weeks)
    first, last = weeks[0]["seed"], weeks[-1]["seed"]

    lines = [
        f"# Simulated weeks: {name} profile",
        "",
        "Written by `scripts/simulate.py`. A week is 168 hourly runs of the real",
        "pipeline over the fakes, with faults drawn from the profile by",
        "`random.Random(seed)`; invariants I1 to I6 and the day-level requirements",
        "are checked after every hour.",
        "",
        f"- Seeds {first} to {last}: {len(weeks):,} weeks, {hours:,} hours with a run, "
        f"{sum(outcomes.values()) - outcomes['missed']:,} runs.",
        f"- {seconds / 60:.1f} minutes with {processes} processes, "
        f"{seconds * processes / len(weeks):.2f} process-seconds a week.",
        f"- Weeks with a clock change in their time zone: {changes}.",
        f"- Steps the tables of M1 and M2 do not have: {disagreements}.",
        "",
        "## Violations",
        "",
        *_violation_lines(weeks),
        "",
        "## The bound",
        "",
        *bound_lines(failed, len(weeks)),
        "",
        "The unit is the week. Weeks are independent draws because each is built",
        "from its own seed on a fresh database; the runs inside a week share a",
        "database and are not.",
        "",
        "Every line of the table is conditional on three things. The profile: the",
        "weeks are drawn from the rates in `tests/simulation/profile.py`, most of",
        "which are assumptions, and a service that meets other faults, or these at",
        "other rates, is not described. The fakes: sources, model, email provider",
        "and clock are stand-ins, a run takes no time, and a fault the fakes cannot",
        "produce was never drawn. The oracle: a week counts as failed when one of",
        "the checks in `tests/simulation/week.py` fails, so a defect that breaks",
        "none of them is not counted.",
        "",
        "## What the weeks contained",
        "",
        *_table(outcomes, "Outcome of a run"),
        "",
        *_fault_table(_total(weeks, "faults_drawn"), _total(weeks, "faults_met")),
        "",
        "A fault is drawn for every hour and met only when a run gets as far as",
        "the thing that fails. Most hours the schedule skips the run after three",
        "writes and before any fetch, model call or send.",
        "",
        *_table(zones, "Time zone"),
        "",
        *_table(_total(weeks, "links_followed"), "Link followed"),
        "",
        f"- Digests recorded as sent: {_sum(weeks, 'digests_sent'):,}; digests in "
        f"the inbox: {_sum(weeks, 'digests_delivered'):,}.",
        f"- Digests the provider accepted and the service never recorded, past "
        f"their day (the documented exception to the inbox check): "
        f"{_sum(weeks, 'deliveries_unknown')}.",
        f"- Failed, crashed and abandoned runs: {_sum(weeks, 'failed_runs'):,}, "
        f"{_sum(weeks, 'failed_runs') / len(weeks):.3f} a week.",
        "",
        "## Days without a digest",
        "",
        f"{without} of {days:,} whole local days had no digest in the inbox: the",
        f"daily email arrived on {(days - without) / days:.3%} of days (95 % Wilson",
        f"interval {low:.3%} to {high:.3%}; days of one week are not independent, so",
        "the interval is somewhat too narrow).",
        "",
        *_table(_total(weeks, "days_without_digest"), "Reason"),
        "",
        "## Model coverage of the weeks",
        "",
        "The walks in `tests/model` execute every transition and every pair of",
        "these three models.",
        "",
        *coverage_lines(*coverage),
        "",
        "## Profile",
        "",
        "```json",
        json.dumps(profiles.as_mapping(profile), indent=1),
        "```",
        "",
    ]

    return "\n".join(lines)


def _write_weeks(
    path: Path,
    profile: FaultProfile,
    weeks: list[Week],
    *,
    seconds: float,
    processes: int,
) -> None:
    """One week a line, without the transition counts, which `coverage.json` adds
    up."""

    rows = [
        json.dumps(
            {
                key: value
                for key, value in week.items()
                if key not in {"transitions", "pairs"}
            },
            sort_keys=True,
        )
        for week in weeks
    ]

    head = json.dumps(
        {
            "profile": profiles.as_mapping(profile),
            "seconds": round(seconds, 1),
            "processes": processes,
        }
    )

    path.write_text(
        head[:-1] + ',\n"weeks": [\n' + ",\n".join(rows) + "\n]}\n", encoding="utf-8"
    )


def campaign(
    name: str,
    profile: FaultProfile,
    seeds: range,
    *,
    processes: int,
    suffix: str,
    out: Path,
) -> int:
    weeks, seconds = run_weeks(profile, seeds, processes=processes)
    coverage = (_total(weeks, "transitions"), _total(weeks, "pairs"))
    out.mkdir(parents=True, exist_ok=True)

    _write_weeks(
        out / f"weeks{suffix}.json",
        profile,
        weeks,
        seconds=seconds,
        processes=processes,
    )

    (out / f"coverage{suffix}.json").write_text(
        json.dumps(
            {"transitions": coverage[0], "pairs": coverage[1]},
            indent=1,
            sort_keys=True,
        ),
        encoding="utf-8",
    )

    (out / f"summary{suffix}.md").write_text(
        summary(
            name,
            profile,
            weeks,
            seconds=seconds,
            processes=processes,
            coverage=coverage,
        ),
        encoding="utf-8",
    )

    return sum(1 for week in weeks if week["violations"])


def sensitivity_row(name: str, weeks: list[Week]) -> dict[str, object]:
    failed = sum(1 for week in weeks if week["violations"])
    days, without, low, high = availability(weeks)

    return {
        "variant": name,
        "weeks": len(weeks),
        "weeks_with_a_violation": failed,
        "upper_bound": stats.clopper_pearson_upper(failed, len(weeks)),
        "digests_per_week": _sum(weeks, "digests_delivered") / len(weeks),
        "days": days,
        "days_without_digest": without,
        "days_with_digest_share": (days - without) / days,
        "days_with_digest_low": low,
        "days_with_digest_high": high,
        "reasons": dict(sorted(_total(weeks, "days_without_digest").items())),
        "failed_runs_per_week": _sum(weeks, "failed_runs") / len(weeks),
        "deliveries_unknown": _sum(weeks, "deliveries_unknown"),
        "violations": _violation_lines(weeks) if failed else [],
    }


def sensitivity_table(rows: list[dict[str, object]]) -> list[str]:
    lines = [
        "| Profile | Weeks | Weeks with a violation | Upper bound | Digests a week "
        "| Days | Days without a digest | Days with a digest (95 % interval) "
        "| Failed runs a week |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    for row in rows:
        reasons = ", ".join(
            f"{count} {reason}"
            for reason, count in row["reasons"].items()  # type: ignore[attr-defined]
        )

        lines.append(
            f"| {row['variant']} | {row['weeks']} | {row['weeks_with_a_violation']} | "
            f"{row['upper_bound']:.2%} | {row['digests_per_week']:.2f} | "
            f"{row['days']:,} | {row['days_without_digest']}"
            f"{f' ({reasons})' if reasons else ''} | "
            f"{row['days_with_digest_share']:.2%} "
            f"({row['days_with_digest_low']:.2%} to "
            f"{row['days_with_digest_high']:.2%}) | "
            f"{row['failed_runs_per_week']:.2f} |"
        )

    return lines


def sensitivity(
    profile: FaultProfile, seeds: range, *, processes: int, out: Path
) -> int:
    rows: list[dict[str, object]] = []
    started = time.perf_counter()

    for name, variant in profiles.variants(profile).items():
        weeks, _seconds = run_weeks(variant, seeds, processes=processes)
        rows.append(sensitivity_row(name, weeks))
        print(f"{name}: {rows[-1]['weeks_with_a_violation']} weeks failed")  # noqa: T201

    seconds = time.perf_counter() - started
    out.mkdir(parents=True, exist_ok=True)

    (out / "sensitivity.json").write_text(
        json.dumps({"seconds": round(seconds, 1), "rows": rows}, indent=1),
        encoding="utf-8",
    )

    lines = [
        "# Sensitivity of the simulated weeks to the fault rates",
        "",
        "Written by `scripts/simulate.py --sensitivity`. Each row is the base",
        f"profile with one rate ten times higher (capped at {profiles.RATE_CAP}), "
        f"over seeds {seeds[0]} to {seeds[-1]}.",
        "The upper bound is the exact 95 % bound on the probability that a week",
        "breaks an invariant under that row's profile. A day without a digest is",
        "allowed after three failed runs, so the last columns measure availability",
        "and are not violations.",
        "",
        *sensitivity_table(rows),
        "",
        f"{seconds / 60:.1f} minutes with {processes} processes.",
        "",
        "## Violations",
        "",
        *([line for row in rows for line in row["violations"]] or ["None."]),  # type: ignore[attr-defined]
        "",
    ]

    (out / "sensitivity.md").write_text("\n".join(lines), encoding="utf-8")

    return sum(int(str(row["weeks_with_a_violation"])) for row in rows)


def replay(profile: FaultProfile, seed: int) -> int:
    """Prints the week's plan where it has a fault, and what the week found."""

    _quiet()
    plan = plans.draw_week(seed, profile)
    result = asyncio.run(simulate_week(seed, profile))

    print(  # noqa: T201
        f"seed {seed}: {plan.timezone}, delivery hour {plan.delivery_hour}, "
        f"from {plan.start.isoformat()}"
    )

    for hour in plan.hours:
        if hour.has_fault:
            print(dataclasses.replace(hour, new_items=()))  # noqa: T201

    print(json.dumps(dataclasses.asdict(result), indent=1, default=str))  # noqa: T201

    return 0 if result.clean else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--weeks", type=int, default=3000)
    parser.add_argument("--first-seed", type=int, default=0)
    parser.add_argument("--processes", type=int, default=6)
    parser.add_argument("--profile", type=Path, help="a JSON file of rates")
    parser.add_argument("--name", default="base", help="names the output files")
    parser.add_argument("--sensitivity", action="store_true")
    parser.add_argument("--replay", type=int, metavar="SEED")
    parser.add_argument("--out", type=Path, default=_REPORTS)
    arguments = parser.parse_args()

    profile = (
        profiles.BASE if arguments.profile is None else profiles.load(arguments.profile)
    )

    seeds = range(arguments.first_seed, arguments.first_seed + arguments.weeks)

    if arguments.replay is not None:
        return replay(profile, arguments.replay)

    if arguments.sensitivity:
        failed = sensitivity(
            profile, seeds, processes=arguments.processes, out=arguments.out
        )
    else:
        suffix = "" if arguments.name == "base" else f"-{arguments.name}"

        failed = campaign(
            arguments.name,
            profile,
            seeds,
            processes=arguments.processes,
            suffix=suffix,
            out=arguments.out,
        )

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
