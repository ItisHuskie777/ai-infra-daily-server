from collections.abc import Mapping
from collections.abc import Sequence

from app import logging
from app import settings
from app import vectors
from app.vectors import Vector

logger = logging.get_logger(__name__)

# Reports of one event are joined before the editor sees them, so few are left to join.
# A title that tells the model to put everything under it gives a large group.
MAX_GROUP_SIZE = 5


def _is_close(first: Vector, second: Vector) -> bool:
    return (
        vectors.cosine_similarity(first, second)
        >= settings.REDUNDANCY_SIMILARITY_THRESHOLD
    )


def _around_one(
    group: Sequence[str], vectors_by_id: Mapping[str, Vector]
) -> tuple[str, ...]:
    """The largest part of the group whose members are all close to one of them."""

    known = [id_ for id_ in dict.fromkeys(group) if id_ in vectors_by_id]

    parts = [
        tuple(
            id_
            for id_ in known
            if id_ == centre or _is_close(vectors_by_id[centre], vectors_by_id[id_])
        )
        for centre in known
    ]

    return max(parts, key=len, default=())


def plausible_groups(
    groups: Sequence[Sequence[str]], vectors_by_id: Mapping[str, Vector]
) -> tuple[tuple[str, ...], ...]:
    """What the vectors confirm of the groups of event ids the model has made. The model
    reads the words of strangers, and a merge takes an entry away from every reader."""

    kept = tuple(
        part
        for group in groups
        if 2 <= len(part := _around_one(group, vectors_by_id)) <= MAX_GROUP_SIZE
    )

    refused = sum(map(len, groups)) - sum(map(len, kept))

    if refused > 0:
        logger.warning(
            "The model grouped stories that are not alike; they stay apart.",
            extra={"entries": refused, "groups": len(groups)},
        )

    return kept
