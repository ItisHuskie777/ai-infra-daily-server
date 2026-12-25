import time
from collections.abc import Awaitable
from collections.abc import Callable
from typing import NamedTuple


class Page(NamedTuple):
    rows: int
    # Where the next page begins, or None after the last one.
    after: str | None


class Batches:
    """The work of one step, cut into short transactions, and its figures. Between two
    of them it stops when `is_stopped` says so."""

    __slots__ = ("_is_stopped", "longest_seconds", "rows")

    def __init__(self, is_stopped: Callable[[], bool]) -> None:
        self._is_stopped = is_stopped
        self.rows = 0
        self.longest_seconds = 0.0

    async def drain(self, batch: Callable[[int], Awaitable[int]], *, size: int) -> None:
        """Repeats the batch, which gets the size as its limit, until it finds less
        than that."""

        while not self._is_stopped():
            rows = await self._timed(batch(size))
            self.rows += rows

            if rows < size:
                return

    async def walk(self, page: Callable[[str], Awaitable[Page]]) -> None:
        """Calls `page` with the end of the page before it. No id is before ""."""

        after: str | None = ""

        while after is not None and not self._is_stopped():
            done = await self._timed(page(after))
            self.rows += done.rows
            after = done.after

    async def _timed[T](self, work: Awaitable[T]) -> T:
        started = time.perf_counter()
        result = await work
        seconds = round(time.perf_counter() - started, 3)
        self.longest_seconds = max(self.longest_seconds, seconds)

        return result
