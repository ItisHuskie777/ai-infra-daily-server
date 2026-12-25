from datetime import datetime

from pydantic import Field

from app.models import ItemKind
from app.models import Model


class EntrySignals(Model):
    """What delivery scores an entry with for one reader. The content run writes it to
    `edition_entries.signals_json`, and nothing in it is about a reader."""

    relevance: float = Field(ge=0, le=1)
    # The global weight of every source of the entry.
    source_weights: dict[str, float]
    coverage_factor: float
    substance_factor: float
    # Of the newest item. Delivery takes the age at the edition's `published_at`, so a
    # retry computes the same score.
    published_at: datetime
    item_kinds: dict[str, ItemKind]
    # Lower case, for the reader's keyword lists.
    keywords_text: str = Field(max_length=600)
    individual_voice: bool
    lead_source_id: str | None
