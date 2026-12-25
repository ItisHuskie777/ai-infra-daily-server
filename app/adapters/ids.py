import uuid
from abc import ABC
from abc import abstractmethod
from typing import override


class ImplementsIds(ABC):
    """Source of new identifiers, so a test can make them predictable."""

    @abstractmethod
    def new(self) -> str: ...


class TimeOrderedIds(ImplementsIds):
    """A new row goes to the end of its index, which stays small in memory then."""

    __slots__ = ()

    @override
    def new(self) -> str:
        return str(uuid.uuid7())


def default() -> ImplementsIds:
    return TimeOrderedIds()
