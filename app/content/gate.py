from collections.abc import Sequence
from enum import StrEnum
from statistics import median

from app import settings
from app.models import Model

# The median of fewer editions says little about a normal day.
_MIN_EDITIONS_FOR_MEDIAN = 3
MEDIAN_WINDOW_DAYS = 7


class GateReason(StrEnum):
    TOO_FEW_ENTRIES = "too_few_entries"
    TOO_FEW_SECTIONS = "too_few_sections"
    FAR_BELOW_MEDIAN = "far_below_median"
    TOO_MANY_FAILED_SUMMARIES = "too_many_failed_summaries"
    TOO_MANY_SCORED_WITHOUT_MODEL = "too_many_scored_without_model"


class EditionQuality(Model):
    entries: int
    sections: int
    # Entries of the pool that got no text and were left out.
    summaries_failed: int
    # Entries of the pool, those left out included, whose score is the keyword one.
    heuristic: int

    @property
    def _pooled(self) -> int:
        return self.entries + self.summaries_failed

    @property
    def failure_ratio(self) -> float:
        return _ratio(self.summaries_failed, self._pooled)

    @property
    def fallback_ratio(self) -> float:
        return _ratio(self.heuristic, self._pooled)


def _ratio(part: int, whole: int) -> float:
    return 0.0 if whole == 0 else part / whole


def refusals(
    quality: EditionQuality, *, recent_entry_counts: Sequence[int]
) -> tuple[GateReason, ...]:
    """Why the edition is worse than keeping the one readers have; none lets it
    through."""

    has_history = len(recent_entry_counts) >= _MIN_EDITIONS_FOR_MEDIAN

    floor = (
        settings.EDITION_MIN_MEDIAN_RATIO * median(recent_entry_counts)
        if has_history
        else 0.0
    )

    checks = {
        GateReason.TOO_FEW_ENTRIES: quality.entries < settings.EDITION_MIN_ENTRIES,
        GateReason.TOO_FEW_SECTIONS: (
            quality.sections < settings.EDITION_MIN_SECTIONS_WITH_ENTRIES
        ),
        GateReason.FAR_BELOW_MEDIAN: quality.entries < floor,
        GateReason.TOO_MANY_FAILED_SUMMARIES: (
            quality.failure_ratio > settings.EDITION_MAX_SUMMARY_FAILURE_RATIO
        ),
        GateReason.TOO_MANY_SCORED_WITHOUT_MODEL: (
            quality.fallback_ratio > settings.EDITION_MAX_HEURISTIC_RATIO
        ),
    }

    return tuple(reason for reason, holds in checks.items() if holds)
