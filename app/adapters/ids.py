import uuid
from abc import ABC
from abc import abstractmethod
from typing import override


class ImplementsIds(ABC):
    """Source of new identifiers, so a test can make run and digest ids predictable."""

    @abstractmethod
    def new(self) -> str: ...


class RandomIds(ImplementsIds):
    __slots__ = ()

    @override
    def new(self) -> str:
        return str(uuid.uuid4())


class TimeOrderedIds(ImplementsIds):
    """The rows of the accounts are read in the order in which they were made."""

    __slots__ = ()

    @override
    def new(self) -> str:
        return str(uuid.uuid7())


def default() -> ImplementsIds:
    return RandomIds()
