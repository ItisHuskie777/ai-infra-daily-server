"""What the fetch asks of the store, on both engines."""

from datetime import datetime
from datetime import timedelta

import pytest

from app.adapters.database import ImplementsDatabase
from app.models import SourceItem
from app.repositories import SourceRun
from app.repositories.items import ItemRepository
from app.repositories.sources import SourceRepository
from app.sources import normalise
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
class TestLastReads:
    async def _ran(
        self, sources: SourceRepository, *runs: tuple[str, int, str | None]
    ) -> None:
        """Runs of a source, so many minutes after the start, with this error."""

        for source_id, minute, error in runs:
            await sources.record_run(
                SourceRun(
                    source_id=source_id,
                    started_at=_minute(minute),
                    finished_at=_minute(minute),
                    ok=error is None,
                    error=error,
                    detail=None,
                    item_count=0,
                )
            )

    async def _read(self, sources: SourceRepository) -> list[tuple[str, int]]:
        reads = await sources.last_reads(not_asked="quarantined", since=START)

        return [
            (read.source_id, (read.started_at - START) // timedelta(minutes=1))
            for read in reads
        ]

    async def test_the_last_two_of_each_source_are_found_newest_first(
        self, store: ImplementsDatabase
    ) -> None:
        await _items(store)
        sources = SourceRepository(store)

        await self._ran(
            sources,
            ("alpha", 0, "crashed"),
            ("alpha", 1, None),
            ("alpha", 2, "crashed"),
            ("alpha", 3, "quarantined"),
            ("beta", -1, "crashed"),
            ("beta", 0, "fetch_failed"),
        )

        assert await self._read(sources) == [("alpha", 2), ("alpha", 1), ("beta", 0)]

    async def test_what_was_forgiven_is_left_out_for_that_source_alone(
        self, store: ImplementsDatabase
    ) -> None:
        await _items(store)
        sources = SourceRepository(store)
        both = ("alpha", "beta")
        await self._ran(sources, *((name, 1, "crashed") for name in both))

        await sources.forgive(["alpha"], now=_minute(1))
        await self._ran(sources, *((name, 2, "crashed") for name in both))

        assert await self._read(sources) == [("alpha", 2), ("beta", 2), ("beta", 1)]


def _minute(number: int) -> datetime:
    return START + timedelta(minutes=number)
