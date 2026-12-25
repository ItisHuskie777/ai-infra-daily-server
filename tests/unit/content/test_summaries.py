from app.content import summaries
from app.models import DigestEventPlacement
from app.models import DigestSection
from app.models import ItemKind
from app.models import Language
from app.models import StoredItem
from app.models import Topic
from app.repositories.event_summaries import StoredSummary
from app.repositories.event_summaries import SummaryPayload
from tests.unit.pipeline.builders import NOON
from tests.unit.pipeline.builders import ranked_event
from tests.unit.pipeline.builders import stored_item

_REPORT = stored_item("report")
_COMMENT = stored_item("comment", kind=ItemKind.DISCUSSION)
_SECOND_COMMENT = stored_item("second", kind=ItemKind.DISCUSSION)


def _placement(*items: StoredItem) -> DigestEventPlacement:
    return DigestEventPlacement(
        event=ranked_event("a", items),
        section=DigestSection.MODELS,
        position=0,
        item_ids=tuple(item.id for item in items),
    )


def _text(*items: StoredItem) -> StoredSummary:
    ids = tuple(item.id for item in items)

    return StoredSummary(
        event_id="evt-a",
        signature=summaries.signature_of(ids),
        headline="H",
        summary="S",
        language=Language.EN,
        payload=SummaryPayload(url=None),
        item_ids=ids,
        item_kinds={item.id: item.kind for item in items},
        topics=(Topic.MODELS,),
        title_key="h",
        created_at=NOON,
    )


def test_the_order_of_the_items_does_not_matter() -> None:
    assert summaries.signature_of(["a", "b"]) == summaries.signature_of(["b", "a"])
    assert summaries.signature_of(["a"]) != summaries.signature_of(["a", "b"])


def test_a_text_is_kept_until_the_story_has_moved_on() -> None:
    text = _text(_REPORT)

    assert summaries.usable(_placement(_REPORT), [text]) == text
    assert summaries.usable(_placement(_REPORT, _COMMENT), [text]) == text

    assert (
        summaries.usable(_placement(_REPORT, _COMMENT, _SECOND_COMMENT), [text]) is None
    )

    assert (
        summaries.usable(_placement(_REPORT, stored_item("new report")), [text]) is None
    )

    assert summaries.usable(_placement(_REPORT), []) is None


def test_the_text_of_the_very_items_comes_before_a_newer_one() -> None:
    exact = _text(_REPORT, _COMMENT)
    newer = _text(_REPORT)

    assert summaries.usable(_placement(_REPORT, _COMMENT), [newer, exact]) == exact
