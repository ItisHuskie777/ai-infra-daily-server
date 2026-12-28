import math

# The way to the provider can bring two requests closer together than they were made.
_SHARE_OF_REQUESTS = 0.9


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
    """Stops a worker from asking a provider that is failing or has said to wait. One
    failure among good answers says little, so only several in a row open it."""

    __slots__ = ("_failures", "_open_until", "_opened_at", "_refusals", "_throttles")

    _FAILURES_IN_A_ROW = 3
    _FIRST_WAIT = 5.0
    _LONGEST_WAIT = 300.0
    _LONGEST_THROTTLE = 60.0
    # One bad address in a full batch is found with eight refusals, between which other
    # halves are accepted. This many in a row mean that the messages are not at fault.
    _REFUSALS_IN_A_ROW = 20
    # So many more open it again, until something is accepted.
    _REFUSALS_AFTER_OPENING = 5

    def __init__(self) -> None:
        self._open_until = 0.0
        self._opened_at = -math.inf
        self._failures = 0
        self._refusals = 0
        self._throttles = 0

    def is_open(self, *, now: float) -> bool:
        return now < self._open_until

    def seconds_open(self, *, now: float) -> float:
        return max(0.0, self._open_until - now)

    @property
    def is_probing(self) -> bool:
        """After failures opened it: one request at a time until one is accepted."""

        return self._failures >= self._FAILURES_IN_A_ROW

    def is_older(self, asked_at: float) -> bool:
        """Whether a request was made before the last opening. What becomes of it says
        nothing about the provider after that."""

        return asked_at < self._opened_at

    def accepted(self) -> None:
        self._failures = 0
        self._refusals = 0
        self._throttles = 0

    def failed(
        self, *, now: float, asked_at: float, wait: float | None = None
    ) -> float:
        """An error of the provider, or no answer. Returns how long to wait before the
        same is asked again: as the provider said, or twice as long at each failure
        after it has opened."""

        if self.is_older(asked_at):
            return max(self._FIRST_WAIT, self.seconds_open(now=now))

        self._failures += 1

        if wait is not None:
            return self._open(now, wait)

        if not self.is_probing:
            return self._FIRST_WAIT

        doublings = min(self._failures - self._FAILURES_IN_A_ROW, 10)

        return self._open(now, min(self._FIRST_WAIT * 2**doublings, self._LONGEST_WAIT))

    def throttled(self, *, now: float, asked_at: float, wait: float | None) -> float:
        """The provider works and has had enough for now, so nothing is probed after
        the time it asked for."""

        if not self.is_older(asked_at):
            self._throttles += 1

        doubled = min(2.0 ** min(self._throttles, 10), self._LONGEST_THROTTLE)

        return self._open(now, doubled if wait is None else wait)

    def stopped(self, *, now: float, wait: float | None = None) -> float:
        """Nothing will be accepted until somebody mends it."""

        self._failures = max(self._failures, self._FAILURES_IN_A_ROW)

        return self._open(now, self._LONGEST_WAIT if wait is None else wait)

    def refused(self, *, now: float) -> bool:
        """Notes a batch the provider refused for what is in it. True when so many were
        refused in a row that the breaker opens."""

        self._refusals += 1

        if self._refusals < self._REFUSALS_IN_A_ROW:
            return False

        self._refusals -= self._REFUSALS_AFTER_OPENING
        self.stopped(now=now)

        return True

    def _open(self, now: float, seconds: float) -> float:
        # What the provider asks for is no more than advice: an answer that names hours
        # would keep everything back after its cause is gone.
        lasting = min(max(seconds, 1.0), self._LONGEST_WAIT)
        self._open_until = max(self._open_until, now + lasting)
        self._opened_at = now

        return lasting


def request_budget(*, per_second: float, workers: int, now: float) -> SendBudget:
    """The share one worker has of the requests the provider takes, whatever is in
    them. None are saved up, so that no second has more than its share."""

    return SendBudget(
        per_second=per_second * _SHARE_OF_REQUESTS / workers, capacity=1, now=now
    )


def claim_size(*, per_second: float, claim_seconds: float, largest: int) -> int:
    """What the rate lets a worker send in half the life of a claim, but at least one
    digest, or a very low rate would never send any."""

    return max(1, min(largest, math.floor(per_second * claim_seconds / 2)))
