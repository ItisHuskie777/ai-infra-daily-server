from contextlib import AbstractContextManager

import numpy
import threadpoolctl
from numpy.typing import NDArray

type Vector = NDArray[numpy.float32]


def normalise(vector: Vector) -> Vector:
    norm = float(numpy.linalg.norm(vector))

    if norm == 0.0:
        return vector

    return (vector / norm).astype(numpy.float32)


def cosine_similarity(left: Vector, right: Vector) -> float:
    """Both inputs are expected to be unit length, as the embedding adapter returns
    them."""

    return float(numpy.dot(left, right))


def one_thread() -> AbstractContextManager[object]:
    """Holds the linear-algebra library to one thread inside the block. For thousands
    of small products the library's own threads cost several times the work. The limit
    belongs to the process and the block puts back what it found, so two blocks must
    not overlap in time."""

    limit: AbstractContextManager[object] = threadpoolctl.threadpool_limits(
        limits=1, user_api="blas"
    )

    return limit
