"""promtool runs the cases of `deploy/monitoring/alerts.test.yaml` in CI. They are worth
something only while their series begin as those of the processes do. These tests hold
them against the output of a process that has just started."""

import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml

_MONITORING = Path(__file__).resolve().parent.parent.parent / "deploy" / "monitoring"
_RULES = yaml.safe_load((_MONITORING / "alerts.yaml").read_text())
_CASES = yaml.safe_load((_MONITORING / "alerts.test.yaml").read_text())["tests"]
_JOBS = {
    entry["job_name"]
    for entry in yaml.safe_load((_MONITORING / "prometheus.yaml").read_text())[
        "scrape_configs"
    ]
}
# These ask a process of the service; the third asks the site from outside.
_JOBS -= {"aid-outside"}
# Labels that the scraper adds.
_ADDED = {"job", "instance"}


class _Series(NamedTuple):
    case: str
    job: str
    # The name with its own labels, as the process writes them.
    name: str
    first: str


def _series() -> Iterator[_Series]:
    for case in _CASES:
        for given in case["input_series"]:
            name, _, body = given["series"].removesuffix("}").partition("{")
            labels = dict(re.findall(r'(\w+)="([^"]*)"', body))

            own = ",".join(
                f'{label}="{value}"'
                for label, value in sorted(labels.items())
                if label not in _ADDED
            )

            if name != "up" and not name.startswith("probe_"):
                yield _Series(
                    case=case["name"],
                    job=labels["job"],
                    name=f"{name}{{{own}}}" if own else name,
                    first=re.split(r"[ x+]", given["values"])[0],
                )


@pytest.fixture(scope="module")
def at_start() -> dict[str, float]:
    """The series of a process that has done nothing yet, by name. `aid serve` and
    `aid deliver` answer a scraper with the same function."""

    rendered = subprocess.run(
        [
            sys.executable,
            "-c",
            "from app import metrics; print(metrics.render().decode())",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    return {
        line.rpartition(" ")[0]: float(line.rpartition(" ")[2])
        for line in rendered.splitlines()
        if line.startswith("aid_")
    }


def test_a_series_begins_as_a_new_process_shows_it(at_start: dict[str, float]) -> None:
    different = [
        series
        for series in _series()
        if (
            series.first != "_"
            if series.name not in at_start
            else series.first == "_" or float(series.first) != at_start[series.name]
        )
    ]

    assert different == []


def test_what_every_process_shows_is_there_for_every_job(
    at_start: dict[str, float],
) -> None:
    """A gauge that one command never sets is 0 there, which a rule can take for a
    measurement."""

    jobs: dict[tuple[str, str], set[str]] = {}

    for series in _series():
        if series.name in at_start:
            jobs.setdefault((series.case, series.name), set()).add(series.job)

    assert len(jobs) > 20
    assert {key for key, found in jobs.items() if found != _JOBS} == set()


def test_every_alert_is_raised_in_one_case_and_silent_in_another() -> None:
    alerts = {
        rule["alert"]
        for group in _RULES["groups"]
        for rule in group["rules"]
        if "alert" in rule
    }

    checks = [check for case in _CASES for check in case["alert_rule_test"]]
    raised = {check["alertname"] for check in checks if check["exp_alerts"]}
    silent = {check["alertname"] for check in checks if not check["exp_alerts"]}

    assert raised == alerts
    assert silent == alerts


def test_a_healthy_day_is_asked_about_every_metric_of_the_rules() -> None:
    healthy = next(case for case in _CASES if "all is well" in case["name"])

    given = {series["series"].partition("{")[0] for series in healthy["input_series"]}

    used = {
        name
        for group in _RULES["groups"]
        for rule in group["rules"]
        for name in re.findall(r"\baid_\w+", rule["expr"])
    }

    assert used - given == set()
