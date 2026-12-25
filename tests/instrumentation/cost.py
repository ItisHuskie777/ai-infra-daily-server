"""Counting what a run asks of the paid and rate-limited systems (QA4a), and the bound
those counts must stay under.

The bound is read off the code, stage by stage. `E` is the number of fresh events the
run ranks, `B` the events per category of the digest style (10, 15 or 20), `T` the
number of selected entries whose only coverage is Chinese media.

- Ranking (`rank._score_all`): one call per batch of 15 events that have no stored
  score for their current items and the current profile, so at most `ceil(E / 15)`.
  Nothing caps `E`: it grows with the number of sources.
- Review (`edit.review`): one call when at least two entries were selected.
- Originals (`originals._with_original`): at most `ORIGINAL_ARTICLES_PER_EVENT`
  articles per entry, each followed for at most `ORIGINAL_MAX_STEPS` steps with one
  verdict per step, so at most `2 x 2 = 4` calls for each of the `T` entries. Each
  step reads at most `ORIGINAL_MAX_LINKS` linked pages after the article itself.
- Summaries (`summarise.summarise_events`): one call per entry after the cut to the
  budget, so at most `min(E, 7 x B)` over the seven categories.

A count here is a call of `complete_json`, the seam the fake stands at. The real
adapter turns one such call into at most `_JSON_ATTEMPTS` (2) completions, and its
client repeats a request that failed in transport at most twice, so one call is at
most 2 completions and 6 HTTP requests. `tests/unit/adapters/test_llm.py` pins both
factors."""

import math
from dataclasses import dataclass

from app import settings
from app.models import DigestSection
from app.models import DigestStyle
from app.pipeline import rank
from tests.fakes.llm import PLAN
from tests.fakes.llm import SCORE_SHEET
from tests.fakes.llm import SUMMARY
from tests.fakes.llm import VERDICT
from tests.fakes.world import World

VERDICTS_PER_ENTRY = settings.ORIGINAL_ARTICLES_PER_EVENT * settings.ORIGINAL_MAX_STEPS
PAGES_PER_ENTRY = settings.ORIGINAL_ARTICLES_PER_EVENT * (
    1 + settings.ORIGINAL_MAX_STEPS * settings.ORIGINAL_MAX_LINKS
)


@dataclass(frozen=True)
class Calls:
    rank: int = 0
    review: int = 0
    verdict: int = 0
    summary: int = 0
    embeddings: int = 0
    pages: int = 0
    emails: int = 0
    fetches: int = 0

    @property
    def model(self) -> int:
        return self.rank + self.review + self.verdict + self.summary

    def within(self, bound: Calls) -> bool:
        return all(
            getattr(self, name) <= getattr(bound, name)
            for name in self.__dataclass_fields__
        )


class Meter:
    """Reads the counts off the fakes of a world. `since_mark` gives what was asked
    after the last `mark`, so one world can be measured run by run."""

    def __init__(self, world: World) -> None:
        self._world = world
        self._marked = Calls()

    def _total(self) -> Calls:
        world = self._world

        return Calls(
            rank=len(world.llm.calls_for(SCORE_SHEET)),
            review=len(world.llm.calls_for(PLAN)),
            verdict=len(world.llm.calls_for(VERDICT)),
            summary=len(world.llm.calls_for(SUMMARY)),
            # The thread stage asks for the vectors of an empty list when every
            # thread has one; the real adapter answers that without the model.
            embeddings=len([texts for texts in world.embeddings.calls if texts]),
            pages=len(world.http.gets),
            emails=len(world.email.attempts),
            fetches=len(world.adapter.fetched),
        )

    def mark(self) -> None:
        self._marked = self._total()

    def since_mark(self) -> Calls:
        total = self._total()

        return Calls(
            **{
                name: getattr(total, name) - getattr(self._marked, name)
                for name in Calls.__dataclass_fields__
            }
        )


def bound(
    *,
    fresh_events: int,
    new_items: int,
    traced_entries: int,
    sources: int,
    style: DigestStyle,
) -> Calls:
    """The most one run may ask for, from what goes into it."""
    budget = settings.DIGEST_EVENTS_PER_CATEGORY[style]
    selected = min(
        fresh_events, len(DigestSection) * (budget + settings.EDITOR_SPARE_PER_CATEGORY)
    )
    traced = min(traced_entries, selected)

    return Calls(
        rank=math.ceil(fresh_events / rank._RANK_BATCH_SIZE),
        review=1 if selected >= 2 else 0,
        verdict=VERDICTS_PER_ENTRY * traced,
        summary=min(fresh_events, len(DigestSection) * budget),
        # One batch of 50 new items at a time, one text for each event whose centre
        # has no stored vector, and one request for the thread titles without one.
        embeddings=math.ceil(new_items / 50) + fresh_events + 1,
        pages=PAGES_PER_ENTRY * traced,
        emails=1,
        fetches=sources,
    )
