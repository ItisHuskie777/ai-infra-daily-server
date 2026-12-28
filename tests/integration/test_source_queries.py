"""What the fetch asks of the store, on both engines."""

from datetime import timedelta

import pytest

from app import settings
from app.adapters.database import ImplementsDatabase
from app.models import SourceItem
from app.repositories import SourceRun
from app.repositories.items import ItemRepository
from app.repositories.sources import SourceRepository
from app.sources import normalise
from app.sources._common import BREACHES
from tests.fakes.adapters import make_item
from tests.fakes.world import START
from tests.unit.sources.conftest import make_source


async def _items(store: ImplementsDatabase, *items: SourceItem) -> ItemRepository:
    await SourceRepository(store).seed(
        [
            make_source().model_copy(update={"id": source_id})
            for source_id in ("alpha", "beta")
        ],
        now=START,
    )

    repository = ItemRepository(store)
    await repository.insert_new(items, first_seen_at=START)

    return repository


def _at(address: str, source_id: str, *, minutes: int) -> SourceItem:
    item = make_item(source_id, "x", published_at=START - timedelta(minutes=minutes))

    return item.model_copy(
        update={
            "id": normalise.item_id_for(address, origin=source_id),
            "url": address,
            "canonical_url": address,
        }
    )


@pytest.mark.requirement("FR2.1")
class TestAddresses:
    async def test_all_that_is_said_at_an_address_is_found(
        self, store: ImplementsDatabase
    ) -> None:
        page, other = "https://vendor.example.org/a", "https://vendor.example.org/b"
        later = _at(page, "alpha", minutes=1)
        earlier = _at(page, "beta", minutes=2)
        items = await _items(store, later, earlier, _at(other, "beta", minutes=3))

        found = await items.list_by_addresses([page, "https://nobody.example.org/"])

        assert [item.id for item in found] == [earlier.id, later.id]
        assert await items.list_by_addresses([]) == []

    async def test_the_known_addresses_are_the_newest_of_the_source(
        self, store: ImplementsDatabase
    ) -> None:
        addresses = [f"https://vendor.example.org/{n}" for n in range(3)]
        said = [_at(url, "alpha", minutes=n) for n, url in enumerate(addresses)]

        items = await _items(
            store, *said, _at("https://vendor.example.org/z", "beta", minutes=0)
        )

        assert await items.list_addresses("alpha", limit=2) == addresses[:2]


@pytest.mark.requirement("FR1.5")
async def test_the_last_breach_of_each_source_is_found_from_the_boundary_on(
    store: ImplementsDatabase,
) -> None:
    await _items(store)
    sources = SourceRepository(store)
    since = START - timedelta(hours=settings.SOURCE_QUARANTINE_HOURS)
    second = timedelta(seconds=1)

    for source_id, started_at, error in (
        ("alpha", since, "crashed"),
        ("alpha", since + second, "out_of_memory"),
        ("alpha", since + 2 * second, "quarantined"),
        ("beta", since - second, "crashed"),
        ("beta", since + second, "fetch_failed"),
    ):
        await sources.record_run(
            SourceRun(
                source_id=source_id,
                started_at=started_at,
                finished_at=started_at,
                ok=False,
                error=error,
                detail=None,
                item_count=0,
            )
        )

    assert await sources.last_failures(BREACHES, since=since) == {
        "alpha": since + second
    }
