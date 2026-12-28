"""What readers get when others name an address before its publisher does, through
whole runs."""

import json
from datetime import timedelta

import pytest

from app.models import ItemKind
from app.models import SourceCategory
from app.result import is_error
from app.sources import normalise
from tests.fakes.content_world import FULL_EDITION
from tests.fakes.content_world import SUMMARY
from tests.fakes.content_world import ContentWorld

_ADDRESS = "https://vendor.example.org/new-model"


def _publish(content: ContentWorld, source: str, kind: ItemKind, *, url: str) -> None:
    built = normalise.build_item(
        source_id=source,
        origin=source,
        kind=kind,
        url=url,
        canonical_source=_ADDRESS,
        title=f"What {source} says",
        text=f"The text of {source}. " * 20,
        published_at=content.clock.now() - timedelta(minutes=30),
    )

    assert not is_error(built)
    content.adapter.add(source, [built])


async def _entry(content: ContentWorld, edition_id: str | None) -> dict[str, object]:
    rows = await content.database.fetch_all(
        "SELECT DISTINCT e.event_id, e.view_json FROM edition_entries e "
        "JOIN items i ON i.event_id = e.event_id "
        "WHERE e.edition_id = ? AND i.canonical_url = ?",
        (edition_id, _ADDRESS),
    )

    (found,) = [dict(row) for row in rows]

    return found


@pytest.mark.requirement("FR3.1")
@pytest.mark.parametrize(
    ("other", "category", "kind"),
    [
        ("forum", SourceCategory.COMMUNITY, ItemKind.DISCUSSION),
        ("stranger", SourceCategory.MEDIA, ItemKind.MEDIA),
    ],
)
async def test_the_text_is_written_again_from_the_article_of_the_publisher(
    content: ContentWorld, other: str, category: SourceCategory, kind: ItemKind
) -> None:
    await content.add_source(other, category=category)
    await content.add_source("vendor", category=SourceCategory.VENDOR)
    content.llm.on(SUMMARY, _headline_after_the_reports)
    _publish(content, other, kind, url=_ADDRESS)
    before = await _entry(content, (await content.run()).edition_id)
    assert "Written from others" in str(before["view_json"])
    # The publisher has not said it yet.
    assert "vendor.example.org" not in str(before["view_json"])

    content.clock.advance(timedelta(hours=1))
    content.publish_items(FULL_EDITION)
    _publish(content, "vendor", ItemKind.PRIMARY, url=_ADDRESS)
    content.llm.calls.clear()
    after = await _entry(content, (await content.run()).edition_id)

    assert after["event_id"] == before["event_id"]
    view = json.loads(str(after["view_json"]))
    assert "Written from the vendor" in json.dumps(view)
    assert _ADDRESS in json.dumps(view)

    asked = [
        call.user
        for call in content.llm.calls_for(SUMMARY)
        if "The text of vendor." in call.user
    ]

    assert len(asked) == 1
    assert f"The text of {other}." not in asked[0]


def _headline_after_the_reports(user: str) -> dict[str, str]:
    by = "the vendor" if "The text of vendor." in user else "others"

    return {"title": f"Written from {by}", "summary": "Something was released."}
