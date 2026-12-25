from typing import override

from app.adapters.ids import ImplementsIds


class SequentialIds(ImplementsIds):
    """Ids `id-0001`, `id-0002` and so on, so a failing test names the same run and
    digest every time."""

    __slots__ = ("_count", "_prefix")

    def __init__(self, prefix: str = "id") -> None:
        self._prefix = prefix
        self._count = 0

    @override
    def new(self) -> str:
        self._count += 1

        return f"{self._prefix}-{self._count:04d}"
