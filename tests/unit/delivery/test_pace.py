import pytest

from app.delivery.pace import Breaker
from app.delivery.pace import SendBudget
from app.delivery.pace import claim_size


class TestSendBudget:
    def test_a_worker_that_starts_waits_for_its_first_batch(self) -> None:
        budget = SendBudget(per_second=10, capacity=100, now=50)

        assert budget.seconds_until(100, now=50) == 10
        assert budget.seconds_until(100, now=60) == 0

    def test_no_minute_has_more_than_its_share_and_one_batch(self) -> None:
        budget = SendBudget(per_second=10, capacity=100, now=0)
        sent = 0

        for tenth in range(10_000):
            now = tenth / 10

            if budget.seconds_until(30, now=now) == 0:
                budget.take(30, now=now)
                sent += 30

        assert 9_900 <= sent <= 10_000

    def test_a_batch_above_the_capacity_goes_when_the_bucket_is_full(self) -> None:
        budget = SendBudget(per_second=1, capacity=5, now=0)

        assert budget.seconds_until(8, now=5) == 0
        budget.take(8, now=5)
        assert budget.seconds_until(1, now=5) == 4


class TestBreaker:
    def test_it_opens_at_the_third_failure_and_then_for_twice_as_long_each(
        self,
    ) -> None:
        breaker = Breaker()
        waits: list[float] = []
        now = 0.0

        for _ in range(11):
            waits.append(breaker.failed(now=now, asked_at=now))
            now += waits[-1]

        assert waits == [5, 5, 5, 10, 20, 40, 80, 160, 300, 300, 300]
        assert breaker.is_probing

    def test_single_failures_do_not_open_it(self) -> None:
        breaker = Breaker()

        for now in range(0, 100, 10):
            breaker.failed(now=now, asked_at=now)
            breaker.failed(now=now, asked_at=now)
            assert not breaker.is_open(now=now)
            breaker.accepted()

        assert not breaker.is_probing

    def test_requests_from_before_it_opened_do_not_keep_it_open(self) -> None:
        breaker = Breaker()

        for _ in range(3):
            breaker.failed(now=10, asked_at=9)

        waits = [breaker.failed(now=60, asked_at=now) for now in (7, 8, 9)]

        assert waits == [5, 5, 5]
        assert not breaker.is_open(now=60)
        assert breaker.failed(now=61, asked_at=60) == 10

    def test_the_provider_says_how_long(self) -> None:
        breaker = Breaker()

        assert breaker.failed(now=100, asked_at=99, wait=42) == 42
        assert breaker.is_open(now=141)
        assert not breaker.is_open(now=142)

    @pytest.mark.parametrize("kind", ["failed", "throttled", "stopped"])
    def test_no_answer_of_the_provider_closes_it_for_hours(self, kind: str) -> None:
        breaker = Breaker()

        waits = {
            "failed": lambda: breaker.failed(now=0, asked_at=0, wait=36_000),
            "throttled": lambda: breaker.throttled(now=0, asked_at=0, wait=36_000),
            "stopped": lambda: breaker.stopped(now=0, wait=36_000),
        }

        assert waits[kind]() == 300
        assert not breaker.is_open(now=300)

    def test_a_short_wait_does_not_end_a_longer_one(self) -> None:
        """Requests that were under way when it stopped are answered after it."""

        breaker = Breaker()
        breaker.stopped(now=0)

        breaker.throttled(now=1, asked_at=0, wait=1)

        assert breaker.seconds_open(now=10) == 290

    def test_too_many_requests_pause_all_of_them_and_nothing_is_probed(self) -> None:
        breaker = Breaker()

        said = breaker.throttled(now=0, asked_at=0, wait=90)
        is_open = breaker.is_open(now=89)

        waits = [
            breaker.throttled(now=now, asked_at=now, wait=None) for now in (90, 91)
        ]

        assert (said, is_open) == (90, True)
        assert waits == [4, 8]
        assert not breaker.is_probing

    def test_an_accepted_batch_closes_it(self) -> None:
        breaker = Breaker()

        for _ in range(3):
            breaker.failed(now=0, asked_at=0)

        breaker.accepted()

        assert not breaker.is_probing
        assert breaker.failed(now=100, asked_at=100) == 5

    def test_what_somebody_has_to_mend_is_probed_every_five_minutes(self) -> None:
        breaker = Breaker()

        assert breaker.stopped(now=0) == 300
        assert breaker.is_open(now=299)
        assert breaker.is_probing

    def test_only_refusals_in_a_row_open_it(self) -> None:
        breaker = Breaker()
        first = [breaker.refused(now=0) for _ in range(19)]
        breaker.accepted()

        second = [breaker.refused(now=0) for _ in range(20)]
        third = [breaker.refused(now=300) for _ in range(5)]

        assert first == [False] * 19
        assert second == [*[False] * 19, True]
        assert third == [*[False] * 4, True]
        assert breaker.is_open(now=599)


@pytest.mark.parametrize(("per_second", "expected"), [(10, 100), (0.5, 45), (0.001, 1)])
def test_no_more_is_claimed_than_the_rate_sends_in_half_a_claim(
    per_second: float, expected: int
) -> None:
    assert claim_size(per_second=per_second, claim_seconds=180, largest=100) == expected
