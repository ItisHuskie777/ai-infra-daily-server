import math


class SendBudget:
    """The share of the send rate one worker has, as a bucket that fills with time. It
    starts empty, so a worker that is restarted again and again does not send faster
    than one that runs. The clock is `time.monotonic`, handed in as a value."""

    __slots__ = ("_capacity", "_filled_at", "_rate", "_tokens")

    def __init__(self, *, per_second: float, capacity: float, now: float) -> None:
        self._rate = per_second
        self._capacity = capacity
        self._tokens = 0.0
        self._filled_at = now

    def seconds_until(self, messages: int, *, now: float) -> float:
        """How long to wait before `take` may be called for so many. More than the
        bucket holds are let through when it is full, and are then owed."""

        self._fill(now)
        missing = min(messages, self._capacity) - self._tokens

        return max(0.0, missing / self._rate)

    def take(self, messages: int, *, now: float) -> None:
        self._fill(now)
        self._tokens -= messages

    def _fill(self, now: float) -> None:
        gained = max(0.0, now - self._filled_at) * self._rate
        self._tokens = min(self._capacity, self._tokens + gained)
        self._filled_at = now


class Breaker:
    """Stops a worker from asking a provider that is failing or has said to wait."""

    __slots__ = ("_failures", "_open_until", "_refusals")

    _FIRST_WAIT = 5.0
    _LONGEST_WAIT = 300.0
    # One bad address in a full batch is found with eight refusals, between which other
    # halves are accepted. This many in a row mean that the messages are not at fault.
    _REFUSALS_IN_A_ROW = 20

    def __init__(self) -> None:
        self._open_until = 0.0
        self._failures = 0
        self._refusals = 0

    def is_open(self, *, now: float) -> bool:
        return now < self._open_until

    @property
    def is_probing(self) -> bool:
        """After a failure one batch at a time, until one is accepted."""

        return self._failures > 0

    def accepted(self) -> None:
        self._failures = 0
        self._refusals = 0

    def failed(self, *, now: float, wait: float | None = None) -> float:
        """Returns for how long it stays open: as long as the provider asked, or twice
        as long as the last time."""

        self._failures += 1
        doubled = self._FIRST_WAIT * 2 ** min(self._failures - 1, 10)
        seconds = min(doubled, self._LONGEST_WAIT) if wait is None else max(wait, 1.0)
        self._open_until = max(self._open_until, now + seconds)

        return seconds

    def refused(self, *, now: float) -> bool:
        """Notes a batch the provider refused for what is in it. True when so many were
        refused in a row that the breaker opens."""

        self._refusals += 1

        if self._refusals < self._REFUSALS_IN_A_ROW:
            return False

        self._refusals = 0
        self.failed(now=now, wait=self._LONGEST_WAIT)

        return True


def claim_size(*, per_second: float, claim_seconds: float, largest: int) -> int:
    """What the rate lets a worker send in half the life of a claim, but at least one
    digest, or a very low rate would never send any."""

    return max(1, min(largest, math.floor(per_second * claim_seconds / 2)))
