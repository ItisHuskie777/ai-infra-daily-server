"""The statistics of the timed runs and of the simulated weeks, each short enough to
check by hand. Only the standard library is used.

    uv run python scripts/stats.py            # writes reports/statistics.md

It reads `reports/performance/runs.json` and `reports/performance/scaling.json`, which
`tests/performance` writes when `PERFORMANCE_FILE` and `PERFORMANCE_SCALING_FILE` name
them. `reports/` is not tracked.
"""

import itertools
import json
import math
import sys
from pathlib import Path

_REPORTS = Path(__file__).resolve().parent.parent / "reports"
_Z95 = 1.959964


def wilson_interval(successes: int, trials: int) -> tuple[float, float]:
    """95 % interval for a proportion. Unlike the plain normal interval it stays
    inside [0, 1] and behaves for proportions near 0 and 1."""

    if trials == 0:
        return (0.0, 1.0)

    share = successes / trials
    spread = _Z95**2 / trials
    centre = (share + spread / 2) / (1 + spread)

    half = (
        _Z95
        * math.sqrt(share * (1 - share) / trials + spread / (4 * trials))
        / (1 + spread)
    )

    return (max(0.0, centre - half), min(1.0, centre + half))


def rule_of_three(runs_without_failure: int) -> float:
    """95 % upper bound on the probability that one run fails, after that many
    independent runs with no failure: solve (1 - p)^n = 0.05, which is about 3 / n.
    The runs must be independent draws from one distribution for the bound to hold."""

    return 1 - 0.05 ** (1 / runs_without_failure)


def _beta_fraction(a: float, b: float, x: float) -> float:
    """The continued fraction of the incomplete beta function, by Lentz's method
    (Press et al., Numerical Recipes, section 6.4). It converges fast for
    x < (a + 1) / (a + b + 2), which the caller arranges."""

    tiny = 1e-300
    c = 1.0
    d = 1 - (a + b) * x / (a + 1)
    d = 1 / (d if abs(d) > tiny else tiny)
    fraction = d

    for m in range(1, 10_000):
        for numerator in (
            m * (b - m) * x / ((a + 2 * m - 1) * (a + 2 * m)),
            -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1)),
        ):
            d = 1 + numerator * d
            d = 1 / (d if abs(d) > tiny else tiny)
            c = 1 + numerator / c
            c = c if abs(c) > tiny else tiny
            fraction *= d * c

        if abs(d * c - 1) < 1e-15:
            break

    return fraction


def regularised_incomplete_beta(a: float, b: float, x: float) -> float:
    """I_x(a, b): the probability that a Beta(a, b) variable is at most x. The
    binomial distribution is the same function: k or fewer failures in n trials with
    failure probability p has probability 1 - I_p(k + 1, n - k)."""

    if x <= 0:
        return 0.0

    if x >= 1:
        return 1.0

    front = math.exp(
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log1p(-x)
    )

    if x < (a + 1) / (a + b + 2):
        return front * _beta_fraction(a, b, x) / a

    return 1 - front * _beta_fraction(b, a, 1 - x) / b


def beta_quantile(share: float, a: float, b: float) -> float:
    """The x with I_x(a, b) = share, by bisection: the function rises from 0 to 1,
    and 200 halvings are more than a float can tell apart."""

    low, high = 0.0, 1.0

    for _ in range(200):
        middle = (low + high) / 2

        if regularised_incomplete_beta(a, b, middle) < share:
            low = middle
        else:
            high = middle

    return (low + high) / 2


def clopper_pearson_upper(
    failures: int, trials: int, confidence: float = 0.95
) -> float:
    """The exact one-sided upper bound on a failure probability after `failures` in
    `trials` independent trials (Clopper and Pearson, 1934): the largest p under
    which seeing so few failures still has probability 1 - confidence. With no
    failure it is 1 - (1 - confidence)^(1/n), which the rule of three rounds to
    3 / n. Exact means the bound holds for every n, not only for large ones; it
    still needs the trials to be independent draws from one distribution."""

    if failures >= trials:
        return 1.0

    if failures == 0:
        return float(1 - (1 - confidence) ** (1 / trials))

    return beta_quantile(confidence, failures + 1, trials - failures)


# Two priors for a failure probability: every value equally likely beforehand, and
# the Jeffreys prior, which a change of scale leaves as it is.
UNIFORM_PRIOR = (1.0, 1.0)
JEFFREYS_PRIOR = (0.5, 0.5)


def posterior_upper(
    failures: int,
    trials: int,
    *,
    prior: tuple[float, float] = UNIFORM_PRIOR,
    confidence: float = 0.95,
) -> float:
    """The upper credible bound on the failure probability: with a Beta(a, b) prior
    the posterior after the trials is Beta(a + failures, b + trials - failures), and
    the failure probability is below this value with probability `confidence`."""

    return beta_quantile(confidence, prior[0] + failures, prior[1] + trials - failures)


def probability_failure_free(
    failures: int,
    trials: int,
    ahead: int,
    *,
    prior: tuple[float, float] = UNIFORM_PRIOR,
) -> float:
    """The posterior probability that the next `ahead` trials all pass: the mean of
    (1 - p)^ahead over the posterior, B(a, b + ahead) / B(a, b) with the posterior's
    a and b. For a uniform prior and no failure it is (n + 1) / (n + ahead + 1),
    Laplace's rule of succession."""

    a = prior[0] + failures
    b = prior[1] + trials - failures

    return math.exp(
        math.lgamma(b + ahead)
        + math.lgamma(a + b)
        - math.lgamma(b)
        - math.lgamma(a + b + ahead)
    )


def percentile(values: list[float], share: float) -> float:
    """The smallest value with at least `share` of the sample at or below it."""

    ordered = sorted(values)

    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def runs_needed_for_bound(share: float, confidence: float = 0.95) -> int:
    """The sample size from which the largest value is an upper bound on the `share`
    percentile at that confidence: the chance that all n independent values fall below
    the percentile is share^n, and it must be at most 1 - confidence."""

    return math.ceil(math.log(1 - confidence) / math.log(share))


def lag1_autocorrelation(values: list[float]) -> float:
    """Correlation of each value with the one before it. For independent runs it is
    near zero, within about 1.96 / sqrt(n) either way; a larger value means runs made
    one after another are not independent, and a bound that assumes they are is too
    confident."""

    mean = sum(values) / len(values)
    spread = sum((value - mean) ** 2 for value in values)

    if spread == 0:
        return 0.0

    return (
        sum(
            (before - mean) * (after - mean)
            for before, after in itertools.pairwise(values)
        )
        / spread
    )


def _load(name: str) -> dict[str, object] | None:
    path = _REPORTS / name

    if not path.exists():
        return None

    loaded: dict[str, object] = json.loads(path.read_text(encoding="utf-8"))

    return loaded


def _performance_lines() -> list[str]:
    data = _load("performance/runs.json")

    if data is None:
        return ["No timed runs recorded."]

    seconds = [float(value) for value in data["seconds"]]  # type: ignore[attr-defined]
    needed = runs_needed_for_bound(0.95)
    stages: dict[str, list[float]] = data["stage_seconds"]  # type: ignore[assignment]
    slowest = sorted(stages, key=lambda stage: -percentile(stages[stage], 0.5))[:4]
    half = len(seconds) // 2

    lines = [
        f"- Runs: {len(seconds)}, each over {data['sources']} sources and "
        f"{data['items']} items, one after another in one process on one workload.",
        "- Median time of the four slowest stages: "
        + ", ".join(
            f"{stage} {percentile(stages[stage], 0.5):.2f} s" for stage in slowest
        )
        + ".",
        f"- Median {percentile(seconds, 0.5):.2f} s, 95th percentile "
        f"{percentile(seconds, 0.95):.2f} s, largest {max(seconds):.2f} s.",
    ]

    if len(seconds) >= needed:
        lines.append(
            f"- If the {len(seconds)} runs were independent (at least {needed} are "
            "needed), the largest would be an upper bound on the 95th percentile at "
            "95 % confidence, whatever the distribution."
        )

    correlation = lag1_autocorrelation(seconds)
    band = _Z95 / math.sqrt(len(seconds))
    first = sum(seconds[:half]) / half
    second = sum(seconds[half:]) / (len(seconds) - half)

    detail = (
        f"The correlation of each run with the one before it is {correlation:.2f}, "
        f"where independent runs would stay within {band:.2f} of zero, and the mean "
        f"of the first half is {first:.3f} s against {second:.3f} s for the second."
    )

    if abs(correlation) > band:
        lines.append(
            f"- They are not quite independent. {detail} The bound is therefore "
            "somewhat too confident."
        )
    else:
        lines.append(f"- {detail} That is consistent with independent runs.")

    lines.append(
        "- All runs use one workload, so the percentile describes the noise of the "
        "machine on that workload and not the spread over the days the service meets."
    )

    return lines


def _scaling_lines() -> list[str]:
    data = _load("performance/scaling.json")

    if data is None:
        return ["No runs at other loads recorded."]

    points: list[dict[str, object]] = data["points"]  # type: ignore[assignment]

    lines = [
        "| Load | Sources | Items | Runs | Median | Slowest | Slowest stage "
        "| Time against the row above | Growth exponent |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    before: dict[str, object] | None = None

    for point in points:
        seconds = [float(value) for value in point["seconds"]]  # type: ignore[attr-defined]
        median = float(str(point["median_seconds"]))
        stages: dict[str, float] = point["median_stage_seconds"]  # type: ignore[assignment]
        stage = max(stages, key=lambda name: stages[name])
        growth = ("", "")

        if before is not None:
            ratio = median / float(str(before["median_seconds"]))
            load = float(str(point["factor"])) / float(str(before["factor"]))
            growth = (f"{ratio:.2f} times", f"{math.log(ratio) / math.log(load):.2f}")

        lines.append(
            f"| {point['factor']} | {point['sources']} | {point['items']} | "
            f"{len(seconds)} | {median:.2f} s | {max(seconds):.2f} s | "
            f"{stage} {stages[stage]:.2f} s | {growth[0]} | {growth[1]} |"
        )

        before = point

    lines.extend(
        [
            "",
            "The growth exponent is log(time ratio) / log(load ratio): 1 is linear, 2 "
            "is the square of the load.",
        ]
    )

    return lines


def main() -> int:
    text = [
        "# Statistics",
        "",
        "Written by `scripts/stats.py` from the files in `reports/performance/`.",
        "",
        "## Pipeline overhead (QA1)",
        "",
        *_performance_lines(),
        "",
        "## Overhead at other loads",
        "",
        *_scaling_lines(),
        "",
    ]

    _REPORTS.mkdir(parents=True, exist_ok=True)
    (_REPORTS / "statistics.md").write_text("\n".join(text), encoding="utf-8")

    return 0


if __name__ == "__main__":
    sys.exit(main())
