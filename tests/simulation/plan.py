"""Draws one week from a profile. Everything random about a week is drawn here, from
one `random.Random(seed)`, before any run is made, and the result is plain data. A
week can therefore be replayed from its seed, and a failing week can be cut down by
removing faults from its plan and running the plan again."""

import dataclasses
import math
import random
from dataclasses import dataclass
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from zoneinfo import ZoneInfo

from tests.simulation.profile import FaultProfile

SOURCE_OK = "ok"
SOURCE_ERROR = "error"
SOURCE_RAISES = "raises"
SOURCE_TIMEOUT = "timeout"
EMAIL_OK = "ok"
EMAIL_REFUSED = "refused"
EMAIL_REPLY_LOST = "reply_lost"
LLM_INVALID = "invalid"
LLM_ERROR = "error"

# A fault further into a run than this never happens: no run makes as many writes or
# model calls. Leaving it out keeps a printed plan readable.
_WRITES_IN_VIEW = 2000
_CALLS_IN_VIEW = 400
_STORY_MEMORY_HOURS = 48


@dataclass(frozen=True, slots=True)
class NewItem:
    source: str
    slug: str
    story: str


@dataclass(frozen=True, slots=True)
class Click:
    # "quiz", "more", "less" or "mute".
    kind: str
    # In [0, 1): which of the links of that kind.
    pick: float


@dataclass(frozen=True, slots=True)
class HourPlan:
    """What happens in one hour, in the order the simulation applies it: items
    arrive, the owner may follow a link, then the scheduler starts a run with these
    faults waiting for it."""

    index: int
    jitter_seconds: int = 0
    missed: bool = False
    overlap: bool = False
    new_items: tuple[NewItem, ...] = ()
    click: Click | None = None
    # Source id and fault for every source that fails this hour.
    source_faults: tuple[tuple[str, str], ...] = ()
    email: str = EMAIL_OK
    llm_outage: bool = False
    # Position of a model call within the run, from 1, and what happens to it.
    llm_call_faults: tuple[tuple[int, str], ...] = ()
    # The write of the run, from 1, at which each database fault happens.
    write_fails_at: int | None = None
    write_cancelled_at: int | None = None
    write_killed_at: int | None = None

    @property
    def has_fault(self) -> bool:
        return self != HourPlan(
            index=self.index,
            jitter_seconds=self.jitter_seconds,
            new_items=self.new_items,
            click=self.click,
        )


@dataclass(frozen=True, slots=True)
class WeekPlan:
    seed: int
    # The first instant of a local Monday.
    start: datetime
    timezone: str
    delivery_hour: int
    sources: tuple[str, ...]
    feed_length: int
    hours: tuple[HourPlan, ...]

    def without_faults_except(self, *indexes: int) -> WeekPlan:
        """The same week with the faults of every other hour removed: the tool for
        cutting a failing week down to the hours that matter."""

        kept = tuple(
            hour
            if hour.index in indexes
            else HourPlan(
                index=hour.index,
                jitter_seconds=hour.jitter_seconds,
                new_items=hour.new_items,
                click=hour.click,
            )
            for hour in self.hours
        )

        return dataclasses.replace(self, hours=kept)


def _weighted[T](rng: random.Random, weights: tuple[tuple[T, float], ...]) -> T:
    total = sum(weight for _value, weight in weights)
    mark = rng.random() * total

    for value, weight in weights:
        mark -= weight

        if mark < 0:
            return value

    return weights[-1][0]


def _first_at(rng: random.Random, rate: float, *, in_view: int) -> int | None:
    """The position of the first failure when each position fails independently with
    probability `rate`: a geometric draw. One number is drawn whatever the rate."""

    drawn = rng.random()

    if rate <= 0:
        return None

    if rate >= 1:
        return 1

    position = int(math.log(1 - drawn) / math.log(1 - rate)) + 1

    return position if position <= in_view else None


def _every_at(rng: random.Random, rate: float, *, in_view: int) -> list[int]:
    """Every failing position up to `in_view`, by geometric gaps."""

    positions: list[int] = []
    position = 0

    while True:
        gap = _first_at(rng, rate, in_view=in_view)

        if gap is None or position + gap > in_view:
            return positions

        position += gap
        positions.append(position)


def _poisson(rng: random.Random, mean: float) -> int:
    """Knuth's method; the means here are far below one."""

    limit = math.exp(-mean)
    count = 0
    product = rng.random()

    while product > limit:
        count += 1
        product *= rng.random()

    return count


def _week_start(rng: random.Random, year: int, timezone: str) -> datetime:
    first = date(year, 1, 1)
    first_monday = first + timedelta(days=(7 - first.weekday()) % 7)
    monday = first_monday + timedelta(weeks=rng.randrange(52))
    local = datetime(monday.year, monday.month, monday.day, tzinfo=ZoneInfo(timezone))

    return local.astimezone(UTC)


class _Outage:
    """One external system: a fault that held last hour holds this hour with
    probability `continues`, and otherwise a new one may start."""

    __slots__ = ("_continues", "_current", "_starts")

    def __init__(self, starts: tuple[tuple[str, float], ...], continues: float) -> None:
        self._starts = starts
        self._continues = continues
        self._current: str | None = None

    def next(self, rng: random.Random) -> str | None:
        stays = rng.random() < self._continues
        mark = rng.random()

        if self._current is not None and stays:
            return self._current

        self._current = None

        for fault, rate in self._starts:
            mark -= rate

            if mark < 0:
                self._current = fault

                break

        return self._current


class _News:
    """Numbers the items of a week and remembers which stories are recent."""

    __slots__ = ("_count", "_profile", "_recent")

    def __init__(self, profile: FaultProfile) -> None:
        self._profile = profile
        self._count = 0
        self._recent: list[tuple[int, str]] = []

    def arrivals(self, rng: random.Random, hour: int) -> tuple[NewItem, ...]:
        profile = self._profile

        self._recent = [
            (seen, story)
            for seen, story in self._recent
            if hour - seen < _STORY_MEMORY_HOURS
        ]

        items: list[NewItem] = []

        for source in profile.sources:
            for _ in range(_poisson(rng, profile.items_per_source_per_day / 24)):
                self._count += 1
                slug = f"post-{self._count:05d}"
                story = slug

                if self._recent and rng.random() < profile.story_repeated:
                    story = self._recent[rng.randrange(len(self._recent))][1]

                self._recent.append((hour, story))
                items.append(NewItem(source=source, slug=slug, story=story))

        return tuple(items)


def draw_week(seed: int, profile: FaultProfile, *, days: int = 7) -> WeekPlan:
    """The plan of one week. The same seed and profile give the same plan on any
    machine: the generator is seeded with an integer and nothing else is read."""

    rng = random.Random(seed)
    timezone = _weighted(rng, profile.timezones)
    delivery_hour = rng.randrange(24)

    if rng.random() < profile.delivery_hour_as_deployed:
        delivery_hour = profile.deployed_delivery_hour

    start = _week_start(rng, profile.year, timezone)
    news = _News(profile)

    source_starts = (
        (SOURCE_ERROR, profile.source_error),
        (SOURCE_RAISES, profile.source_raises),
        (SOURCE_TIMEOUT, profile.source_timeout),
    )

    sources = {
        source: _Outage(source_starts, profile.outage_continues)
        for source in profile.sources
    }

    email = _Outage(((EMAIL_REFUSED, profile.email_refused),), profile.outage_continues)
    llm = _Outage((("outage", profile.llm_outage),), profile.outage_continues)
    hours: list[HourPlan] = []

    for index in range(days * 24):
        source_faults = tuple(
            (source, fault)
            for source, outage in sources.items()
            if (fault := outage.next(rng)) is not None
        )

        refused = email.next(rng) is not None
        reply_lost = rng.random() < profile.email_reply_lost
        llm_outage = llm.next(rng) is not None
        invalid = _every_at(rng, profile.llm_reply_invalid, in_view=_CALLS_IN_VIEW)
        failed = _every_at(rng, profile.llm_call_error, in_view=_CALLS_IN_VIEW)
        call_faults = {position: LLM_INVALID for position in invalid}
        call_faults.update(dict.fromkeys(failed, LLM_ERROR))
        followed = rng.random() < profile.link_followed
        click = Click(kind=_weighted(rng, profile.link_weights), pick=rng.random())
        email_fault = EMAIL_OK

        if refused:
            email_fault = EMAIL_REFUSED
        elif reply_lost:
            email_fault = EMAIL_REPLY_LOST

        hours.append(
            HourPlan(
                index=index,
                jitter_seconds=rng.randrange(profile.jitter_seconds + 1),
                missed=rng.random() < profile.hour_missed,
                overlap=rng.random() < profile.runs_overlap,
                new_items=news.arrivals(rng, index),
                click=click if followed else None,
                source_faults=source_faults,
                email=email_fault,
                llm_outage=llm_outage,
                llm_call_faults=tuple(sorted(call_faults.items())),
                write_fails_at=_first_at(
                    rng, profile.write_fails, in_view=_WRITES_IN_VIEW
                ),
                write_cancelled_at=_first_at(
                    rng, profile.write_cancelled, in_view=_WRITES_IN_VIEW
                ),
                write_killed_at=_first_at(
                    rng, profile.write_killed, in_view=_WRITES_IN_VIEW
                ),
            )
        )

    return WeekPlan(
        seed=seed,
        start=start,
        timezone=timezone,
        delivery_hour=delivery_hour,
        sources=profile.sources,
        feed_length=profile.feed_length,
        hours=tuple(hours),
    )
