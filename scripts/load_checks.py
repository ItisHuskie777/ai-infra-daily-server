"""What the load test decides and counts with, apart from processes and database.

A verdict rests on the record of the provider, which is written by another program than
the one that is tested."""

import json
import math
import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from itertools import pairwise
from pathlib import Path

from app import settings

# The objective of docs/operations/slo.md.
ON_TIME = timedelta(minutes=45)
ON_TIME_SHARE = 0.99
_SHOWN = 5
# The clocks of the provider and the test are read one after the other.
_CLOCK_MARGIN = timedelta(seconds=1)
_RELEASE_MARGIN = timedelta(minutes=1)
_LATENESS_MINUTES = (0, 1, 5, 10, 15, 30, 45, 60)
_STATEMENT = re.compile(
    r"^(?P<at>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+) UTC .*?duration: (?P<ms>[\d.]+) ms"
    r"  (?:execute [^:]*|statement): (?P<sql>.*)"
)
_DIGITS = re.compile(r"\d+")
_LONG_LIST = re.compile(r"\(\$#(?:, ?\$#)+\)|(?:\(\$#[^()]*\([^()]*\)\),? ?)+")
_PROVIDER_RATES = (10, 14, 25, 50, 100, 200, 500)
_READERS = (10_000, 50_000, 100_000)


@dataclass(frozen=True, slots=True)
class Accepted:
    """One recipient of one message, as the provider wrote it down."""

    at: datetime
    key: str
    id: str
    to: str
    sender: str


class Record:
    """The provider's record, read as it grows."""

    __slots__ = ("_offset", "_path", "lines")

    def __init__(self, path: Path) -> None:
        self._path = path
        self._offset = 0
        self.lines: list[Accepted] = []

    def refresh(self) -> list[Accepted]:
        if not self._path.exists():
            return self.lines

        with self._path.open("rb") as file:
            file.seek(self._offset)
            added = file.read()

        # The end can be half a line that is still being written.
        whole = added[: added.rfind(b"\n") + 1]
        self._offset += len(whole)

        for line in whole.splitlines():
            entry = json.loads(line)

            self.lines.append(
                Accepted(
                    at=datetime.fromisoformat(entry["at"]),
                    key=entry["key"],
                    id=entry["id"],
                    to=entry["to"],
                    sender=entry["from"],
                )
            )

        return self.lines

    def digests(self) -> list[Accepted]:
        return [
            line
            for line in self.refresh()
            if line.sender.endswith("<digest@news.example.org>")
        ]


def shown(values: Collection[str]) -> str:
    listed = ", ".join(sorted(values)[:_SHOWN])

    return listed if len(values) <= _SHOWN else f"{listed} and more"


def judge_receipts(
    received: Sequence[str], *, owed: Collection[str], allowed: Collection[str] = ()
) -> list[str]:
    """Everybody in `owed` has exactly one, those in `allowed` at most one, and nobody
    else any."""

    counts = Counter(received)
    missing = set(owed) - counts.keys()
    doubled = {address for address, count in counts.items() if count > 1}
    strangers = counts.keys() - set(owed) - set(allowed)
    failures: list[str] = []

    for found, text in (
        (missing, "got no digest"),
        (doubled, "got more than one digest"),
        (strangers, "got a digest and must not"),
    ):
        if found:
            failures.append(f"{len(found)} {text}: {shown(found)}")

    return failures


def judge_stored(
    accepted: Mapping[str, str],
    stored: Mapping[str, tuple[str, str | None]],
    *,
    owed: Collection[str],
) -> list[str]:
    """The service must know what it did. `accepted` has the id the provider gave to the
    digest of each address, `stored` the state and the id the service noted."""

    wrong = {
        address
        for address, message_id in accepted.items()
        if stored.get(address) != ("sent", message_id)
    }

    unsent = {
        address
        for address in owed
        if address not in stored or stored[address][0] != "sent"
    }

    failures: list[str] = []

    for found, text in (
        (wrong, "accepted digests are not stored as sent"),
        (unsent, "readers have no digest that is stored as sent"),
    ):
        if found:
            failures.append(f"{len(found)} {text}: {shown(found)}")

    return failures


def judge_release(moments: Sequence[datetime], *, released_at: datetime) -> list[str]:
    """`moments` are those at which readers who are no canaries got the edition."""

    before = sum(at < released_at - _CLOCK_MARGIN for at in moments)
    failures: list[str] = []

    if before:
        failures.append(f"{before} readers got the edition before its release")

    if len(moments) == 0 or min(moments) > released_at + _RELEASE_MARGIN:
        failures.append("the edition was held for longer than it should")

    return failures


def judge_leavers(
    left: Collection[str],
    *,
    got: Collection[str],
    times: Mapping[str, tuple[str, str | None]],
) -> list[str]:
    """`times` has for each stored unsubscribe its time and that of the batch with the
    digest of the same reader. After the unsubscribe there may be no batch."""

    unknown = set(left) - times.keys()

    wrong = {
        address
        for address in set(got) & set(left) & times.keys()
        if (batch_at := times[address][1]) is None or batch_at > times[address][0]
    }

    failures: list[str] = []

    if unknown:
        failures.append(f"{len(unknown)} unsubscribes are not stored")

    if wrong:
        failures.append(
            f"{len(wrong)} got a digest that was put together after they left: "
            f"{shown(wrong)}"
        )

    return failures


def on_time_share(late: Sequence[float], *, owed: int) -> float:
    """A digest that never came is late too."""

    limit = ON_TIME.total_seconds()

    return sum(seconds <= limit for seconds in late) / owed if owed else 1.0


def percentile(ordered: Sequence[float], share: float) -> float:
    """The smallest value with at least `share` of the sorted sample at or below it."""

    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def distribution(values: Sequence[float]) -> dict[str, float]:
    if len(values) == 0:
        return {}

    ordered = sorted(values)

    return {
        "p50": round(percentile(ordered, 0.5), 4),
        "p95": round(percentile(ordered, 0.95), 4),
        "p99": round(percentile(ordered, 0.99), 4),
        "max": round(ordered[-1], 4),
    }


def by_minutes(late: Sequence[float]) -> dict[str, int]:
    """How many were late by how much. A bound belongs to the group above it."""

    counts = Counter(
        max(0, bisect_right(_LATENESS_MINUTES, seconds / 60) - 1) for seconds in late
    )

    names = [
        *(f"{low}-{high} min" for low, high in pairwise(_LATENESS_MINUTES)),
        f"over {_LATENESS_MINUTES[-1]} min",
    ]

    return {name: counts[index] for index, name in enumerate(names)}


def middle(moments: Sequence[datetime]) -> tuple[datetime, datetime] | None:
    """From the tenth to the ninetieth percent of the messages: without the start, when
    workers read the edition, and without the end, when the queue runs dry."""

    ordered = sorted(moments)

    if len(ordered) < 10:
        return None

    return ordered[len(ordered) // 10], ordered[len(ordered) * 9 // 10]


def rate_in_the_middle(moments: Sequence[datetime]) -> float:
    span = middle(moments)

    if span is None or span[0] == span[1]:
        return 0.0

    # Messages of one batch share a moment, so the batch that opens the span is counted
    # out: it was made before.
    count = sum(span[0] < moment <= span[1] for moment in moments)

    return count / (span[1] - span[0]).total_seconds()


def bucket_quantile(buckets: Mapping[float, float], share: float) -> float:
    """The way Prometheus does it: evenly spread inside a bucket. The last bound that is
    finite stands for everything above it."""

    total = buckets.get(math.inf, 0)
    wanted = share * total
    low, below = 0.0, 0.0

    for bound, count in sorted(buckets.items()):
        if count >= wanted and count > below:
            if bound == math.inf:
                return low

            return low + (bound - low) * (wanted - below) / (count - below)

        low, below = bound, count

    return 0.0


def share_within(buckets: Mapping[float, float], bound: float) -> float:
    total = buckets.get(math.inf, 0)

    return buckets.get(bound, 0) / total if total else 0.0


def _shape(sql: str) -> str:
    """One text for a statement whatever the number of its parameters."""

    return _LONG_LIST.sub("(..)", _DIGITS.sub("#", sql))[:110].strip()


def statements(
    log: str, *, share: float, begin: datetime, end: datetime, digests: int
) -> dict[str, object]:
    """An estimate from the statements PostgreSQL wrote to its log, which are a sample
    of `share` of all."""

    calls: Counter[str] = Counter()
    milliseconds: dict[str, float] = {}

    for line in log.splitlines():
        found = _STATEMENT.match(line)

        if found is None:
            continue

        at = datetime.fromisoformat(f"{found['at']}+00:00")

        if begin <= at <= end:
            shape = _shape(found["sql"])
            calls[shape] += 1
            milliseconds[shape] = milliseconds.get(shape, 0) + float(found["ms"])

    longest = sorted(milliseconds.items(), key=lambda pair: -pair[1])

    return {
        "sampled": calls.total(),
        "per_digest": round(calls.total() / share / max(1, digests), 2),
        "most_time": [
            {
                "statement": shape,
                "calls_per_digest": round(calls[shape] / share / max(1, digests), 3),
                "mean_ms": round(total / calls[shape], 3),
                "seconds": round(total / share / 1000, 2),
            }
            for shape, total in longest[:8]
        ],
    }


def provider_table(*, capacity: float) -> list[dict[str, object]]:
    """The time from the first due digest to the last, for readers who are all due in
    one hour. It is calculated: the slower of the digests' share of the provider's rate
    and `capacity`, which is what our side was measured to do.

    The digests fall due evenly over the jitter and are sent in that order, so the last
    is the latest."""

    share = 1 - settings.TRANSACTIONAL_SHARE
    spread = settings.DELIVERY_JITTER_MINUTES
    rows: list[dict[str, object]] = []

    for rate in _PROVIDER_RATES:
        speed = min(rate * share, capacity) if capacity > 0 else rate * share

        for readers in _READERS:
            minutes = readers / speed / 60

            rows.append(
                {
                    "provider_messages_per_second": rate,
                    "readers": readers,
                    "limited_by": "provider" if rate * share <= speed else "workers",
                    "minutes": round(max(minutes, spread), 1),
                    "meets_objective": ON_TIME_SHARE * (minutes - spread)
                    <= ON_TIME.total_seconds() / 60,
                }
            )

    return rows
