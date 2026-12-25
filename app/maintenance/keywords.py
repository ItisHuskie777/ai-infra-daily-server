import json
from collections import Counter
from datetime import datetime

from app import settings
from app.maintenance.batches import Batches
from app.maintenance.batches import Page
from app.maintenance.context import MaintenanceContext

_PAGE = 1_000
# What delivery looks for in a story when it chooses for one reader.
_LISTS = ("topics", "keywords_include")


def words_of(interests_json: str) -> frozenset[str]:
    """In the form in which the content run and the delivery compare them."""

    try:
        interests = json.loads(interests_json)
    except ValueError:
        # NOTE: The json module has no reader that does not raise. One damaged row
        # must not cost the others their keywords.
        return frozenset()

    if not isinstance(interests, dict):
        return frozenset()

    entries = [
        str(entry).strip().lower()
        for name in _LISTS
        if isinstance(interests.get(name), list)
        for entry in interests[name]
    ]

    return frozenset(entry for entry in entries if entry != "")


async def recount(ctx: MaintenanceContext, now: datetime, batches: Batches) -> None:
    """A keyword that few readers have can point to one of them, so only those of at
    least `POOL_KEYWORD_MIN_USERS` leave the memory of this process. The words are not
    logged."""

    counts: Counter[str] = Counter()
    is_complete = False

    async def count(after: str) -> Page:
        nonlocal is_complete
        readers = await ctx.interests.page(after=after, limit=_PAGE)

        for _, interests_json in readers:
            counts.update(words_of(interests_json))

        is_complete = len(readers) < _PAGE

        return Page(rows=0, after=None if is_complete else readers[-1][0])

    await batches.walk(count)

    # A count that was stopped half way would drop keywords that are still shared.
    if not is_complete:
        return

    shared = sorted(
        (
            (word, readers)
            for word, readers in counts.items()
            if readers >= settings.POOL_KEYWORD_MIN_USERS
        ),
        key=lambda entry: (-entry[1], entry[0]),
    )

    chosen = shared[: settings.POOL_KEYWORDS_MAX]
    await ctx.keywords.replace(chosen)
    batches.rows += len(chosen)
