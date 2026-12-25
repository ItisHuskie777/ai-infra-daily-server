"""M3, the delivery of one local day (requirements FR7.1 and FR2.2).

The state is what the next hourly run will decide from: whether today's digest went
out, whether the delivery hour has come, and how many of today's runs failed. Source:
`run._decide`, `run._attempt`, `run._resend_undelivered` and `run._deliver` in
`app/pipeline/run.py`, and `schedule.should_send_now`.

A run that was killed is counted as a failure from the moment it dies, because the next
run marks it abandoned before it decides anything."""

from tests.models.base import Model
from tests.models.base import Transition as T

NOT_DUE = "not_due"
DUE = "due"
FAILED_1 = "failed_1"
FAILED_2 = "failed_2"
EXHAUSTED = "exhausted"
SENT = "sent"

# The clock reaches the delivery hour.
REACH_HOUR = "reach_hour"
# An hourly run with the email provider working.
RUN_OK = "run_ok"
# An hourly run with the email provider refusing.
RUN_EMAIL_FAILS = "run_email_fails"
# An hourly run whose process dies after the provider accepted the email and before the
# send is recorded. The lease it held runs out 90 minutes later; the event includes
# that wait.
KILL_AFTER_SEND = "kill_after_send"
# `aid run --force` with the provider working.
FORCE_OK = "force_ok"
# `aid run --dry-run`.
DRY_RUN = "dry_run"
# The clock moves to the next local day, before the delivery hour.
NEXT_DAY = "next_day"

# What the run reports.
OUT_SENT = "sent"
OUT_FAILED = "failed"
OUT_SKIPPED = "skipped"
OUT_DRY_RUN = "dry_run"
OUT_KILLED = "killed"

_RETRYING = (DUE, FAILED_1, FAILED_2)
_NEXT_FAILURE = {DUE: FAILED_1, FAILED_1: FAILED_2, FAILED_2: EXHAUSTED}
_ALL = (NOT_DUE, DUE, FAILED_1, FAILED_2, EXHAUSTED, SENT)

MODEL = Model(
    name="delivery",
    states=_ALL,
    events=(
        REACH_HOUR,
        RUN_OK,
        RUN_EMAIL_FAILS,
        KILL_AFTER_SEND,
        FORCE_OK,
        DRY_RUN,
        NEXT_DAY,
    ),
    initial=NOT_DUE,
    transitions=(
        T(NOT_DUE, REACH_HOUR, DUE),
        *(T(state, REACH_HOUR, state) for state in _ALL if state != NOT_DUE),
        *(T(state, NEXT_DAY, NOT_DUE) for state in _ALL),
        # Before the hour the schedule skips every run that is not forced.
        T(NOT_DUE, RUN_OK, NOT_DUE, OUT_SKIPPED),
        T(NOT_DUE, RUN_EMAIL_FAILS, NOT_DUE, OUT_SKIPPED),
        T(NOT_DUE, KILL_AFTER_SEND, NOT_DUE, OUT_SKIPPED),
        T(NOT_DUE, DRY_RUN, NOT_DUE, OUT_SKIPPED),
        T(NOT_DUE, FORCE_OK, SENT, OUT_SENT),
        # From the hour on, every run tries until one succeeds or three have failed.
        *(T(state, RUN_OK, SENT, OUT_SENT) for state in _RETRYING),
        *(
            T(state, RUN_EMAIL_FAILS, _NEXT_FAILURE[state], OUT_FAILED)
            for state in _RETRYING
        ),
        *(
            T(state, KILL_AFTER_SEND, _NEXT_FAILURE[state], OUT_KILLED)
            for state in _RETRYING
        ),
        *(T(state, FORCE_OK, SENT, OUT_SENT) for state in _RETRYING),
        # A preview changes nothing and uses up no attempt.
        *(T(state, DRY_RUN, state, OUT_DRY_RUN) for state in _RETRYING),
        # Three failures stop the retries until tomorrow; only `force` goes on.
        T(EXHAUSTED, RUN_OK, EXHAUSTED, OUT_SKIPPED),
        T(EXHAUSTED, RUN_EMAIL_FAILS, EXHAUSTED, OUT_SKIPPED),
        T(EXHAUSTED, KILL_AFTER_SEND, EXHAUSTED, OUT_SKIPPED),
        T(EXHAUSTED, DRY_RUN, EXHAUSTED, OUT_SKIPPED),
        T(EXHAUSTED, FORCE_OK, SENT, OUT_SENT),
        # After the digest went out, the day is finished.
        T(SENT, RUN_OK, SENT, OUT_SKIPPED),
        T(SENT, RUN_EMAIL_FAILS, SENT, OUT_SKIPPED),
        T(SENT, KILL_AFTER_SEND, SENT, OUT_SKIPPED),
        T(SENT, DRY_RUN, SENT, OUT_SKIPPED),
        # `force` ignores the schedule, so it builds and sends a second digest that day.
        T(SENT, FORCE_OK, SENT, OUT_SENT),
    ),
)
