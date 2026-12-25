"""M2, the record of one pipeline run in the `runs` table.

Source: `run._run_holding_lease` and `run._stages` in `app/pipeline/run.py`, and
`RunRepository` in `app/repositories/runs.py`. A run the schedule skips leaves no
record, so `skipped` here is the run that started and found nothing new to send."""

from tests.models.base import Model
from tests.models.base import Transition as T

# The stages a run sets, in order. A run may stop after any of them.
STAGES = (
    "seed",
    "fetch",
    "embed",
    "cluster",
    "threads",
    "rank",
    "select",
    "review",
    "originals",
    "summarise",
    "compose",
    "persist",
    "deliver",
)

ABSENT = "absent"
RUNNING = "running"
SENT = "sent"
FAILED = "failed"
DRY_RUN = "dry_run"
SKIPPED = "skipped"
CANCELLED = "cancelled"
CRASHED = "crashed"
ABANDONED = "abandoned"
FINISHED = (SENT, FAILED, DRY_RUN, SKIPPED, CANCELLED, CRASHED, ABANDONED)

START = "start"
ADVANCE = "advance"
FINISH_SENT = "finish_sent"
FINISH_FAILED = "finish_failed"
FINISH_DRY_RUN = "finish_dry_run"
FINISH_SKIPPED = "finish_skipped"
FINISH_CANCELLED = "finish_cancelled"
FINISH_CRASHED = "finish_crashed"
ABANDON = "abandon"
PRUNE = "prune"

FINISH_EVENTS = {
    FINISH_SENT: SENT,
    FINISH_FAILED: FAILED,
    FINISH_DRY_RUN: DRY_RUN,
    FINISH_SKIPPED: SKIPPED,
    FINISH_CANCELLED: CANCELLED,
    FINISH_CRASHED: CRASHED,
}

_NOT_BY_THE_PIPELINE = (
    "The repository does not refuse it, and the pipeline never does it: a run id is "
    "used for one run. Checked by review, not by a test."
)
_NOTHING_TO_ACT_ON = "There is no row for the run."

MODEL = Model(
    name="run_record",
    states=(ABSENT, RUNNING, *FINISHED),
    events=(START, ADVANCE, *FINISH_EVENTS, ABANDON, PRUNE),
    initial=ABSENT,
    transitions=(
        T(ABSENT, START, RUNNING),
        T(ABSENT, ABANDON, ABSENT),
        T(ABSENT, PRUNE, ABSENT),
        T(RUNNING, ADVANCE, RUNNING),
        *(T(RUNNING, event, outcome) for event, outcome in FINISH_EVENTS.items()),
        # A later run finds the row still open and closes it.
        T(RUNNING, ABANDON, ABANDONED),
        # Pruning never removes a run that has not finished.
        T(RUNNING, PRUNE, RUNNING),
        *(T(state, ABANDON, state) for state in FINISHED),
        *(T(state, PRUNE, ABSENT) for state in FINISHED),
    ),
    excluded={
        **{(ABSENT, event): _NOTHING_TO_ACT_ON for event in (ADVANCE, *FINISH_EVENTS)},
        (RUNNING, START): _NOT_BY_THE_PIPELINE,
        **{
            (state, event): _NOT_BY_THE_PIPELINE
            for state in FINISHED
            for event in (START, ADVANCE, *FINISH_EVENTS)
        },
    },
)
