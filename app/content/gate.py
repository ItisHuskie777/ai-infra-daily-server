from collections.abc import Sequence
from enum import StrEnum
from statistics import median

from app import settings
from app.models import Model
from app.repositories.editions import EditionSize

# The median of fewer editions says little about a normal day.
_MIN_EDITIONS_FOR_MEDIAN = 3
# NOTE: The refused editions are counted too, so whatever makes them small is the
# normal state after half of this time. The last edition that was published is sent for
# about as long, so a mistake of the gate costs no reader a digest.
MEDIAN_WINDOW_HOURS = 48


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
    # Of the events that were scored.
    items: int
    sources_read: int
    sources_failed: int

    @property
    def _pooled(self) -> int:
        return self.entries + self.summaries_failed

    @property
    def failure_ratio(self) -> float:
        return _ratio(self.summaries_failed, self._pooled)

    @property
    def fallback_ratio(self) -> float:
        return _ratio(self.heuristic, self._pooled)

    @property
    def source_failure_ratio(self) -> float:
        return _ratio(self.sources_failed, self.sources_read)

    @property
    def size(self) -> EditionSize:
        return EditionSize(entries=self.entries, items=self.items)


def _ratio(part: int, whole: int) -> float:
    return 0.0 if whole == 0 else part / whole


def is_far_below(quality: EditionQuality, recent: Sequence[EditionSize]) -> bool:
    """Whether the edition is small for these days."""

    if len(recent) < _MIN_EDITIONS_FOR_MEDIAN:
        return False

    usual = median(size.entries for size in recent)

    return quality.entries < settings.EDITION_MIN_MEDIAN_RATIO * usual


def _is_at_fault(quality: EditionQuality, recent: Sequence[EditionSize]) -> bool:
    """Whether a small edition is small through the run: sources could not be read, or
    far fewer entries came of the same items. In a quiet week the items are few too."""

    usual = median(_ratio(size.entries, size.items) for size in recent)
    share = _ratio(quality.entries, quality.items)

    return (
        quality.source_failure_ratio > settings.EDITION_MAX_SOURCE_FAILURE_RATIO
        or share < settings.EDITION_MIN_MEDIAN_RATIO * usual
    )


def refusals(
    quality: EditionQuality, *, recent: Sequence[EditionSize]
) -> tuple[GateReason, ...]:
    """Why the edition is worse than keeping the one readers have; none lets it
    through."""

    checks = {
        GateReason.TOO_FEW_ENTRIES: quality.entries < settings.EDITION_MIN_ENTRIES,
        GateReason.TOO_FEW_SECTIONS: (
            quality.sections < settings.EDITION_MIN_SECTIONS_WITH_ENTRIES
        ),
        GateReason.FAR_BELOW_MEDIAN: (
            is_far_below(quality, recent) and _is_at_fault(quality, recent)
        ),
        GateReason.TOO_MANY_FAILED_SUMMARIES: (
            quality.failure_ratio > settings.EDITION_MAX_SUMMARY_FAILURE_RATIO
        ),
        GateReason.TOO_MANY_SCORED_WITHOUT_MODEL: (
            quality.fallback_ratio > settings.EDITION_MAX_HEURISTIC_RATIO
        ),
    }

    return tuple(reason for reason, holds in checks.items() if holds)
