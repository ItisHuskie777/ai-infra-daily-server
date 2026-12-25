from collections.abc import Sequence
from typing import Literal

from app.models import Interests
from app.pipeline import _keywords

type Direction = Literal["more", "less"]


def _without_keywords(
    current: Sequence[str], keywords: Sequence[str]
) -> tuple[str, ...]:
    removed = set(keywords)

    return tuple(keyword for keyword in current if keyword.lower() not in removed)


def with_preference(
    interests: Interests, title: str | None, direction: Direction
) -> Interests:
    """Learns the distinctive words of a title that the reader wants more or less of."""

    if direction == "more":
        include = _keywords.extract_keywords(title or "", interests.keywords_include)

        return interests.model_copy(
            update={
                "keywords_include": (*interests.keywords_include, *include),
                "keywords_exclude": _without_keywords(
                    interests.keywords_exclude, include
                ),
            }
        )

    exclude = _keywords.extract_keywords(title or "", interests.keywords_exclude)

    return interests.model_copy(
        update={
            "keywords_exclude": (*interests.keywords_exclude, *exclude),
            "keywords_include": _without_keywords(interests.keywords_include, exclude),
        }
    )
