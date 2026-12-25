from enum import StrEnum

from pydantic import Field

from app.models import Model


class ContentStage(StrEnum):
    SEED = "seed"
    FETCH = "fetch"
    INGEST = "ingest"
    EMBED = "embed"
    CLUSTER = "cluster"
    THREADS = "threads"
    SCORE = "score"
    POOL = "pool"
    REVIEW = "review"
    ORIGINALS = "originals"
    SUMMARISE = "summarise"
    ASSEMBLE = "assemble"
    GATE = "gate"
    PUBLISH = "publish"


class ContentRunStatus(StrEnum):
    """How a run ended, in the words the `runs` table allows."""

    PUBLISHED = "published"
    GATED = "gated"
    PAUSED = "paused"
    DRY_RUN = "dry_run"
    SKIPPED = "skipped"
    FAILED = "failed"
    CANCELLED = "cancelled"
    CRASHED = "crashed"
    ABANDONED = "abandoned"


class ContentOutcome(StrEnum):
    """How a run ended, in the words of the metric `aid_content_runs_total`."""

    PUBLISHED = "published"
    GATED = "gated"
    PAUSED = "paused"
    DRY_RUN = "dry_run"
    LEASE_HELD = "lease_held"
    LEASE_LOST = "lease_lost"
    DEADLINE = "deadline"
    CANCELLED = "cancelled"
    CRASHED = "crashed"

    @property
    def status(self) -> ContentRunStatus:
        match self:
            case ContentOutcome.LEASE_HELD:
                return ContentRunStatus.SKIPPED
            case ContentOutcome.LEASE_LOST | ContentOutcome.DEADLINE:
                return ContentRunStatus.FAILED
            case _:
                return ContentRunStatus(self.value)


class ContentFigures(Model):
    """`runs.detail` of a content run, as JSON. The run is a job that ends before its
    metrics could be read, so the delivery workers export these for it. The keys are
    label values of `app/metrics.py`."""

    outcome: ContentOutcome
    # Why the gate refused the edition, or what a crashed run stopped on.
    reasons: tuple[str, ...] = ()
    stage_seconds: dict[str, float] = Field(default_factory=dict)
    # Stage, then outcome, then the number of calls.
    llm_calls: dict[str, dict[str, int]] = Field(default_factory=dict)
    llm_tokens: dict[str, int] = Field(default_factory=dict)
    # Share of the entries that were scored without the model.
    fallback_ratio: float = 0.0
    keywords_not_admitted: int = 0
    entries: int = 0
    summaries_written: int = 0
    summaries_reused: int = 0
    summaries_failed: int = 0
    # The approval under which cookies of a person were used, if any were.
    cookie_approval: str | None = None
