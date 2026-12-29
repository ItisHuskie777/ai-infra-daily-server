from collections.abc import Sequence
from collections.abc import Set
from datetime import UTC
from datetime import datetime
from datetime import time
from datetime import timedelta
from statistics import median_high
from typing import NamedTuple

from app import settings
from app.repositories.events import Report
from app.repositories.events import ToldEvent


class Place(NamedTuple):
    """In the order of the parts of a story."""

    seen_at: datetime
    began_at: datetime
    event_id: str


def _middle_date(reports: Sequence[Report]) -> datetime:
    """Of one date for each source, so that neither one odd date nor many posts of one
    source move it. The higher middle, since most wrong dates are too early: a day
    without an hour, or a local time that is taken for UTC."""

    dates: dict[str, datetime] = {}

    for report in reports:
        known = dates.get(report.source_id, report.published_at)
        dates[report.source_id] = min(known, report.published_at)

    return median_high(dates.values())


def _began_at(event: ToldEvent) -> datetime:
    """By the reports the event was made of. Later ones do not move it."""

    first = [one for one in event.reports if one.first_seen_at <= event.created_at]

    return _middle_date(first or event.reports)


def _filled_at(event: ToldEvent) -> datetime:
    """When this service had seen half of the sources that the event was first told
    with. A note that nobody was sent can lie there for hours before the reports come
    that make a story of it."""

    seen: dict[str, datetime] = {}

    for report in event.reports:
        if event.first_told_at is None or report.first_seen_at <= event.first_told_at:
            known = seen.get(report.source_id, report.first_seen_at)
            seen[report.source_id] = min(known, report.first_seen_at)

    return median_high(seen.values()) if len(seen) > 0 else event.created_at


def place_of(event: ToldEvent) -> Place:
    """The later part of a story is the one that this service saw later. What a feed
    writes counts only between events of one run, which were seen together."""

    # An event made of reports that were here already is as late as the event.
    seen_at = max(event.created_at, _filled_at(event))

    return Place(seen_at, _began_at(event), event.event_id)


def is_worth_asking(
    source_ids: Set[str], reports: Sequence[Report], *, paper_sources: Set[str]
) -> bool:
    """A lone late report is a repetition, unless the owner of the news speaks again."""

    return len(source_ids) >= settings.TURN_MIN_SOURCES or any(
        report.is_by_owner and report.source_id not in paper_sources
        for report in reports
    )


def _start_of(earlier: Sequence[Report], *, in_one_run: bool) -> datetime:
    """Where the reports were seen late, the dates of several sources say when the story
    began. That of one alone is not believed."""

    dated = _middle_date(earlier)
    seen = min(report.first_seen_at for report in earlier)
    has_one_source = len({report.source_id for report in earlier}) == 1

    if in_one_run:
        return dated

    return seen if has_one_source else min(dated, seen)


def turn_from(earlier: Sequence[Report], *, in_one_run: bool) -> datetime:
    """Reports from before this moment are of the earlier part, for the rule."""

    start = _start_of(earlier, in_one_run=in_one_run)

    return start + timedelta(hours=settings.FOLLOW_UP_AFTER_HOURS)


def _told_at(report: Report, *, in_one_run: bool) -> datetime:
    """A date without an hour says nothing about the hour, and when the report was seen
    does, unless all were seen in one moment."""

    has_hour = report.published_at.astimezone(UTC).time() != time.min

    return report.published_at if has_hour or in_one_run else report.first_seen_at


def _come_together(late: Sequence[Report], *, in_one_run: bool) -> bool:
    """A turn comes as a burst, and echoes trickle."""

    told = [(_told_at(one, in_one_run=in_one_run), one.source_id) for one in late]
    span = timedelta(hours=settings.FOLLOW_UP_BURST_HOURS)

    return any(
        len({source_id for at, source_id in told if start <= at <= start + span})
        >= settings.FOLLOW_UP_MIN_SOURCES
        for start, _ in told
    )


def is_news_by_rule(
    earlier: Sequence[Report], later: Sequence[Report], *, in_one_run: bool
) -> bool:
    """Without the model. Vectors cannot tell a late report from a new turn. Many
    reports that come half a day later are more often a turn, and to tell a story twice
    does less harm than to keep a turn from everybody. They have to come together, be
    seen that late, and most of them be dated that late, because a source that was away
    brings old news."""

    since = turn_from(earlier, in_one_run=in_one_run)
    late = [one for one in later if in_one_run or one.first_seen_at >= since]
    newest: dict[str, datetime] = {}

    for report in late:
        known = newest.get(report.source_id, report.published_at)
        newest[report.source_id] = max(known, report.published_at)

    return (
        _come_together(late, in_one_run=in_one_run)
        and median_high(newest.values()) >= since
    )
