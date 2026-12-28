"""The days that `docs/operations/rollout.md` gives to a new sending domain."""

import re
from dataclasses import dataclass
from pathlib import Path

_ROLLOUT = Path(__file__).parents[2] / "docs/operations/rollout.md"


@dataclass(frozen=True, slots=True)
class Day:
    number: int
    cap: int
    per_second: float


def _numbers(row: str) -> list[float]:
    """Of the rows with this name in all tables, one after the other."""

    lines = re.findall(rf"^\| {row} \|(.*)\|$", _ROLLOUT.read_text(), re.MULTILINE)
    cells = "|".join(lines).split("|")

    return [float(cell.replace(",", "")) for cell in cells]


def days() -> list[Day]:
    return [
        Day(number=int(number), cap=int(cap), per_second=per_second)
        for number, cap, per_second in zip(
            _numbers("Day"),
            _numbers("`DELIVERY_DAILY_CAP`"),
            _numbers("`DIGEST_SENDS_PER_SECOND`"),
            strict=True,
        )
    ]
