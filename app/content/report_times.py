from collections.abc import Sequence
from collections.abc import Set
from datetime import datetime
from datetime import timedelta
from statistics import median_high

from app import settings
from app.repositories.events import Report
from app.repositories.events import ToldEvent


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


def order_key(event: ToldEvent) -> tuple[datetime, datetime, str]:
    """The later part of a story is the one that this service saw later. What a feed
    writes counts only between events of one run, which were seen together."""

    return event.created_at, _began_at(event), event.event_id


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


def is_news_by_rule(
    earlier: Sequence[Report], later: Sequence[Report], *, in_one_run: bool
) -> bool:
    """Without the model. Vectors cannot tell a late report from a new turn. Many
    reports that come half a day later are more often a turn, and to tell a story twice
    does less harm than to keep a turn from everybody. They have to be seen that late,
    and most of them dated that late, because a source that was away brings old news."""

    since = turn_from(earlier, in_one_run=in_one_run)
    late = [one for one in later if in_one_run or one.first_seen_at >= since]
    newest: dict[str, datetime] = {}

    for report in late:
        known = newest.get(report.source_id, report.published_at)
        newest[report.source_id] = max(known, report.published_at)

    return (
        len(newest) >= settings.FOLLOW_UP_MIN_SOURCES
        and median_high(newest.values()) >= since
    )
