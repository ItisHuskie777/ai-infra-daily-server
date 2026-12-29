"""What each of several workers may send, so that together they keep to the rate the
provider allows."""

import pytest

from app import settings
from app.delivery import digests
from app.delivery import outbox
from app.delivery import pace


def test_the_workers_and_the_two_kinds_of_mail_divide_the_rate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "EMAIL_SENDS_PER_SECOND", 40.0)
    monkeypatch.setattr(settings, "TRANSACTIONAL_SHARE", 0.1)
    monkeypatch.setattr(settings, "DELIVERY_WORKERS", 4)

    assert digests.digests_per_second() == pytest.approx(9)
    assert outbox.mails_per_second() == pytest.approx(1)


@pytest.mark.parametrize(
    ("own", "expected"), [(0.0, 9), (2.0, 0.5), (36.0, 9), (500.0, 9)]
)
def test_the_warm_up_slows_the_digests_and_no_account_mail(
    monkeypatch: pytest.MonkeyPatch, own: float, expected: float
) -> None:
    monkeypatch.setattr(settings, "EMAIL_SENDS_PER_SECOND", 40.0)
    monkeypatch.setattr(settings, "DIGEST_SENDS_PER_SECOND", own)
    monkeypatch.setattr(settings, "TRANSACTIONAL_SHARE", 0.1)
    monkeypatch.setattr(settings, "DELIVERY_WORKERS", 4)

    assert digests.digests_per_second() == pytest.approx(expected)
    assert outbox.mails_per_second() == pytest.approx(1)


def test_the_workers_divide_the_requests_and_save_none_up() -> None:
    budget = pace.request_budget(per_second=10, workers=4, now=0)

    waits = [budget.seconds_until(1, now=now) for now in (0, 3_600)]
    budget.take(1, now=3_600)

    assert waits == [pytest.approx(4 / 9), 0]
    assert budget.seconds_until(1, now=3_600) == pytest.approx(4 / 9)
