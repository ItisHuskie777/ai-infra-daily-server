"""What an operator took back does not return with the next edition."""

import json
from datetime import timedelta

import pytest

from app.content import withheld
from app.content_figures import ContentOutcome
from app.models import DigestEventPlacement
from app.models import DigestSection
from app.models import ItemKind
from app.models import RankedEvent
from app.models import SourceItem
from app.pipeline.embed import build_embedding_text
from app.repositories import EditionControl
from app.repositories.editions import EditionRepository
from app.result import is_error
from tests.fakes.content_world import FULL_EDITION
from tests.fakes.content_world import GROUPS
from tests.fakes.content_world import ContentWorld
from tests.fakes.content_world import numbers_of
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import unit
from tests.fakes.llm import SUMMARY


async def _withdraw(content: ContentWorld, event_id: str) -> tuple[str, ...]:
    async with content.database.atomic():
        done = await EditionControl(content.database).unpublish_event(event_id)

    assert not is_error(done)

    return done


async def _event_of(content: ContentWorld, item: SourceItem) -> str:
    row = await content.database.fetch_one(
        "SELECT event_id FROM items WHERE url = ?", (item.url,)
    )

    assert row is not None

    return str(row["event_id"])


async def _entry(
    content: ContentWorld, edition_id: str | None, event_id: str
) -> dict[str, object] | None:
    row = await content.database.fetch_one(
        "SELECT * FROM edition_entries WHERE edition_id = ? AND event_id = ?",
        (edition_id, event_id),
    )

    return None if row is None else dict(row)


async def _views(content: ContentWorld, edition_id: str | None) -> str:
    rows = await content.database.fetch_all(
        "SELECT view_json FROM edition_entries WHERE edition_id = ?",
        (edition_id,),
    )

    return json.dumps([dict(row) for row in rows])


async def _placement(content: ContentWorld, item: SourceItem) -> DigestEventPlacement:
    event = await content.ctx.events.find_by_id(await _event_of(content, item))
    assert not is_error(event)

    return DigestEventPlacement(
        event=RankedEvent(**dict(event), relevance_score=0.5, rationale=""),
        section=DigestSection.MODELS,
        item_ids=tuple(stored.id for stored in event.items),
    )


def _with_original(
    entry: DigestEventPlacement, original: DigestEventPlacement
) -> DigestEventPlacement:
    items = (*original.event.items, *entry.event.items)

    return entry.model_copy(
        update={
            "event": entry.event.model_copy(update={"items": items}),
            "item_ids": tuple(item.id for item in items),
        }
    )


async def _switch_off(content: ContentWorld, source_id: str) -> None:
    await content.ctx.sources.set_enabled(
        source_id, enabled=False, now=content.clock.now()
    )


async def _merged(content: ContentWorld) -> dict[str, object]:
    """Publishes an edition with one entry for two events, and returns the entry."""

    # Too far apart for the clustering, and near enough for one story.
    for title, vector in (("Tale one", unit(0)), ("Tale two", planted(0.69))):
        for item in content.publish_items(title=title):
            content.embeddings.plant(build_embedding_text(item), vector)

    content.llm.on(GROUPS, lambda user: {"same_story": [numbers_of(user, "Tale")]})
    await content.run()
    content.llm.on(GROUPS, lambda _: {"same_story": []})

    rows = await content.rows("SELECT * FROM edition_entries ORDER BY rank")
    (merged,) = [row for row in rows if len(json.loads(str(row["item_ids_json"]))) == 2]

    return dict(merged)


class TestWithdrawnEvents:
    async def test_the_next_edition_has_no_entry_for_the_event(
        self, content: ContentWorld
    ) -> None:
        (extra,) = content.publish_items()
        await content.run()
        event_id = await _event_of(content, extra)

        await _withdraw(content, event_id)
        second = await content.run()

        assert second.figures.outcome is ContentOutcome.PUBLISHED
        assert second.figures.entries == FULL_EDITION
        assert await _entry(content, second.edition_id, event_id) is None

    async def test_a_later_report_of_the_event_does_not_bring_it_back(
        self, content: ContentWorld
    ) -> None:
        (first,) = content.publish_items(story="recall")
        await content.run()
        event_id = await _event_of(content, first)
        await _withdraw(content, event_id)
        (later,) = content.publish_items(story="recall")

        second = await content.run()

        assert await _event_of(content, later) == event_id
        fragments = await _views(content, second.edition_id)
        assert first.url not in fragments
        assert later.url not in fragments

    async def test_the_events_merged_into_its_entry_are_withdrawn_too(
        self, content: ContentWorld
    ) -> None:
        merged = await _merged(content)

        withdrawn = await _withdraw(content, str(merged["event_id"]))
        second = await content.run()

        assert second.figures.outcome is ContentOutcome.PUBLISHED
        assert len(withdrawn) == 2

        for event_id in withdrawn:
            assert await _entry(content, second.edition_id, event_id) is None

    @pytest.mark.parametrize("is_shown", [True, False])
    async def test_publishing_takes_out_an_entry_with_an_item_of_a_withdrawn_event(
        self, content: ContentWorld, *, is_shown: bool
    ) -> None:
        """The withdrawal comes while the edition is made, after the run has looked. It
        names an event without an entry, of which the entry shows an item, or of which
        only its text was written."""

        merged = await _merged(content)
        ids = json.loads(str(merged["item_ids_json"]))
        edition_id, event_id = str(merged["edition_id"]), str(merged["event_id"])

        (other,) = await content.database.fetch_all(
            "SELECT id, event_id FROM items WHERE id IN (?, ?) AND event_id <> ?",
            (*ids, event_id),
        )

        await content.database.execute("UPDATE editions SET state = 'draft'")

        if not is_shown:
            await content.database.execute(
                "UPDATE edition_entries SET item_ids_json = ? WHERE event_id = ?",
                (json.dumps([id_ for id_ in ids if id_ != other["id"]]), event_id),
            )

        await content.database.execute(
            "INSERT INTO withdrawn_events (event_id, withdrawn_with, withdrawn_at) "
            "VALUES (?, ?, app_now())",
            (other["event_id"], other["event_id"]),
        )

        assert await EditionRepository(content.database).publish(
            edition_id, hold=timedelta()
        )

        taken_out = await content.rows(
            "SELECT event_id FROM edition_entries WHERE unpublished = 1"
        )

        assert taken_out == [{"event_id": event_id}]


class TestOriginals:
    async def test_an_original_that_is_held_back_is_not_shown(
        self, content: ContentWorld
    ) -> None:
        """A run can trace an article to a page that is stored already, in a withdrawn
        event or of a source that is switched off."""

        await content.add_source("beta")
        (article, withdrawn) = content.publish_items(2)
        (switched_off,) = content.publish_items(source_id="beta")
        await content.run()
        entry = await _placement(content, article)
        first = await _placement(content, withdrawn)
        second = await _placement(content, switched_off)
        await _withdraw(content, first.event.id)
        await _switch_off(content, "beta")

        retold = await withheld.without_held_back(
            content.ctx, [entry], [_with_original(entry, first)]
        )

        kept = await withheld.without_held_back(
            content.ctx, [entry], [_with_original(entry, second)]
        )

        assert retold == []
        assert kept == [entry]


class TestDisabledSources:
    async def test_its_stored_items_make_no_entry(self, content: ContentWorld) -> None:
        await content.add_source("beta")
        (item,) = content.publish_items(source_id="beta")
        first = await content.run()
        await _switch_off(content, "beta")

        second = await content.run()

        assert item.url in await _views(content, first.edition_id)
        assert second.figures.entries == FULL_EDITION
        assert item.url not in await _views(content, second.edition_id)

    async def test_an_event_with_other_sources_is_written_again_without_it(
        self, content: ContentWorld
    ) -> None:
        await content.add_source("beta")

        (false,) = content.publish_items(
            source_id="beta",
            story="recall",
            title="Beta says all is lost",
            kind=ItemKind.PRIMARY,
        )

        (other,) = content.publish_items(story="recall", title="Alpha on the recall")
        first = await content.run()
        event_id = await _event_of(content, other)
        assert await _event_of(content, false) == event_id
        assert false.url in await _views(content, first.edition_id)
        await _switch_off(content, "beta")
        asked = len(content.llm.calls)

        second = await content.run()

        entry = await _entry(content, second.edition_id, event_id)
        assert entry is not None
        assert other.url in str(entry["view_json"])
        later = content.llm.calls[asked:]
        assert [call.schema_name for call in later].count(SUMMARY) == 1
        assert false.url not in json.dumps(entry, default=str)
        assert all("Beta says all is lost" not in call.user for call in later)
        assert all(false.url not in call.user for call in later)
