import hashlib
import math
import re
from collections.abc import Sequence
from typing import override

import numpy

from app import vectors
from app.adapters.embeddings import ImplementsEmbeddings
from app.vectors import Vector

DIMENSIONS = 64
_STORY = re.compile(r"\[story:([^\]]+)\]")


def _seeded(text: str) -> Vector:
    seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")
    drawn = numpy.random.default_rng(seed).normal(size=DIMENSIONS)

    return vectors.normalise(drawn.astype(numpy.float32))


def unit(index: int) -> Vector:
    """The `index`-th axis; two different axes have cosine 0."""

    vector = numpy.zeros(DIMENSIONS, dtype=numpy.float32)
    vector[index] = 1.0

    return vector


def planted(cosine: float, *, base: int = 0, other: int = 1) -> Vector:
    """A unit vector whose cosine with `unit(base)` is `cosine`."""

    vector = numpy.zeros(DIMENSIONS, dtype=numpy.float64)
    vector[base] = cosine
    vector[other] = math.sqrt(max(0.0, 1.0 - cosine * cosine))

    return vector.astype(numpy.float32)


def steps_around(threshold: float) -> tuple[numpy.float32, numpy.float32]:
    """The largest 32-bit float below `threshold` and the smallest one not below it:
    the two cosines nearest to the threshold that a stored vector can produce. They
    are one step apart, and the second equals the threshold only if the threshold is
    itself a 32-bit float."""

    nearest = numpy.float32(threshold)

    below = (
        nearest
        if float(nearest) < threshold
        else numpy.nextafter(nearest, numpy.float32(-numpy.inf))
    )

    return below, numpy.nextafter(below, numpy.float32(numpy.inf))


def planted_exactly(cosine: numpy.float32, *, base: int = 0, other: int = 1) -> Vector:
    """A vector whose product with `unit(base)` is `cosine` to the last bit: every
    other term of the sum is zero, so nothing is rounded. Its length is 1 only to
    within rounding, which the pipeline does not check."""

    vector = numpy.zeros(DIMENSIONS, dtype=numpy.float32)
    vector[base] = cosine
    vector[other] = numpy.float32(math.sqrt(1.0 - float(cosine) ** 2))

    return vector


class HashEmbeddings(ImplementsEmbeddings):
    """Deterministic vectors without a model. A text carrying a `[story:k]` marker gets
    the vector of story `k` plus a little noise from the whole text, so texts of one
    story cluster together (cosine about 0.97) and different stories do not (cosine
    near 0). A text without a marker gets a vector from its hash alone. `plant` fixes
    the vector of one exact text, for tests that need a chosen cosine."""

    __slots__ = ("_planted", "calls", "noise")

    def __init__(self, *, noise: float = 0.25) -> None:
        self.noise = noise
        self.calls: list[list[str]] = []
        self._planted: dict[str, Vector] = {}

    def plant(self, text: str, vector: Vector) -> None:
        self._planted[text] = vector

    def vector_for(self, text: str) -> Vector:
        fixed = self._planted.get(text)

        if fixed is not None:
            return fixed

        story = _STORY.search(text)

        if story is None:
            return _seeded(text)

        mixed = _seeded(f"story:{story.group(1)}") + self.noise * _seeded(text)

        return vectors.normalise(mixed.astype(numpy.float32))

    @override
    async def embed(self, texts: Sequence[str]) -> list[Vector]:
        self.calls.append(list(texts))

        return [self.vector_for(text) for text in texts]

    @override
    async def close(self) -> None:
        return None
