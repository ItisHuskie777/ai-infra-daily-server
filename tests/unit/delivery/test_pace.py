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
    def test_the_wait_doubles_up_to_five_minutes(self) -> None:
        breaker = Breaker()

        waits = [breaker.failed(now=0) for _ in range(9)]

        assert waits == [5, 10, 20, 40, 80, 160, 300, 300, 300]

    def test_the_provider_says_how_long(self) -> None:
        breaker = Breaker()

        assert breaker.failed(now=100, wait=42) == 42
        assert breaker.is_open(now=141)
        assert not breaker.is_open(now=142)
        assert breaker.is_probing

    def test_an_accepted_batch_closes_it(self) -> None:
        breaker = Breaker()
        breaker.failed(now=0)
        breaker.accepted()

        assert not breaker.is_probing
        assert breaker.failed(now=100) == 5

    def test_only_refusals_in_a_row_open_it(self) -> None:
        breaker = Breaker()
        first = [breaker.refused(now=0) for _ in range(19)]
        breaker.accepted()

        second = [breaker.refused(now=0) for _ in range(20)]

        assert first == [False] * 19
        assert second == [*[False] * 19, True]
        assert breaker.is_open(now=299)


@pytest.mark.parametrize(("per_second", "expected"), [(10, 100), (0.5, 45), (0.001, 1)])
def test_no_more_is_claimed_than_the_rate_sends_in_half_a_claim(
    per_second: float, expected: int
) -> None:
    assert claim_size(per_second=per_second, claim_seconds=180, largest=100) == expected
