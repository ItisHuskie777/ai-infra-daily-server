"""The table of `docs/operations/rollout.md`, counted through with the real budgets for
a day on which every reader is due in the same hour. The real loops send the first days
of it in `tests/integration/delivery/test_warm_up.py`."""

import pytest

from app import settings
from app.delivery import digests
from app.delivery import outbox
from app.delivery._common import Timings
from tests.fakes import warm_up
from tests.fakes.warm_up import Day

# `AidDigestsWaiting` pages from here on, which is long before the 45 minutes.
_WAITS_TOO_LONG = 1_200
_JITTER_SECONDS = 900


def _latenesses(readers: int) -> list[float]:
    """Of each digest, in the order of the due times. Two workers that had nothing to do
    for an hour claim what is due, wait for the rate and send it."""

    due = [index * _JITTER_SECONDS / readers for index in range(readers)]
    claim_seconds = Timings().claim
    claim = digests.claim_size(claim_seconds=claim_seconds)

    budgets = [
        digests.create_budget(claim_seconds=claim_seconds, now=-3_600)
        for _ in range(settings.DELIVERY_WORKERS)
    ]

    free_at = [0.0 for _ in budgets]
    latenesses: list[float] = []

    while len(latenesses) < readers:
        worker = free_at.index(min(free_at))
        now = max(free_at[worker], due[len(latenesses)])
        batch = [at for at in due[len(latenesses) :][:claim] if at <= now]
        sent_at = now + budgets[worker].seconds_until(len(batch), now=now)
        budgets[worker].take(len(batch), now=sent_at)
        latenesses.extend(sent_at - at for at in batch)
        free_at[worker] = sent_at

    return latenesses


@pytest.mark.parametrize("day", warm_up.days(), ids=lambda day: f"day-{day.number}")
def test_a_day_of_the_table_is_on_time(
    day: Day, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DIGEST_SENDS_PER_SECOND", day.per_second)
    monkeypatch.setattr(settings, "EMAIL_SENDS_PER_SECOND", 32.0)
    monkeypatch.setattr(settings, "TRANSACTIONAL_SHARE", 0.1)
    monkeypatch.setattr(settings, "DELIVERY_WORKERS", 2)

    latenesses = _latenesses(day.cap)

    # NOTE: Half an hour for all, of which the last is due after a quarter.
    assert 600 < max(latenesses) < _WAITS_TOO_LONG
    # As many account mails as an hour may ask for.
    assert outbox.mails_per_second() * 2 * 3_600 > settings.SIGNUP_MAILS_PER_HOUR


def test_the_table_has_every_day_until_all_readers_are_in() -> None:
    days = warm_up.days()

    assert [day.number for day in days] == list(range(1, 18))
    assert days[-1].cap == 50_000
