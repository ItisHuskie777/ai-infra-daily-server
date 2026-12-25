from datetime import datetime
from datetime import timedelta
from typing import override

from app.adapters.clock import ImplementsClock


class SteppingClock(ImplementsClock):
    """A clock that moves only when the test moves it."""

    __slots__ = ("_now",)

    def __init__(self, start: datetime) -> None:
        self._now = start

    @override
    def now(self) -> datetime:
        return self._now

    def advance(self, step: timedelta) -> None:
        self._now += step

    def set(self, moment: datetime) -> None:
        self._now = moment
