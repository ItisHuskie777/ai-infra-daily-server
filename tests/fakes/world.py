from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from datetime import timedelta

from app.adapters.browser import ImplementsBrowser
from app.adapters.clock import ImplementsClock
from app.adapters.database import ImplementsDatabase
from app.adapters.database import SqliteDatabase
from app.adapters.embeddings import ImplementsEmbeddings
from app.adapters.http import ImplementsHttp
from app.adapters.ids import ImplementsIds
from app.adapters.llm import ImplementsLlm
from app.content import source_policy
from app.context import ImplementsPageReader
from app.context import ImplementsSourceAdapter
from app.models import ItemKind
from app.models import Language
from app.models import RssConfig
from app.models import Source
from app.models import SourceCategory
from app.models import SourceItem
from app.repositories import EventRepository
from app.repositories import ItemRepository
from app.repositories import SourceRepository
from app.repositories import ThreadRepository
from app.result import is_error
from tests.fakes import stores
from tests.fakes.adapters import ScriptedAdapter
from tests.fakes.adapters import make_item
from tests.fakes.clock import SteppingClock
from tests.fakes.database import FaultyDatabase
from tests.fakes.embeddings import HashEmbeddings
from tests.fakes.gate import Gate
from tests.fakes.gate import GatedAdapter
from tests.fakes.gate import GatedDatabase
from tests.fakes.gate import GatedEmbeddings
from tests.fakes.gate import GatedHttp
from tests.fakes.gate import GatedLlm
from tests.fakes.http import TableHttp
from tests.fakes.ids import SequentialIds
from tests.fakes.llm import ScriptedLlm
from tests.fakes.pages import DirectPageReader

# A Monday.
START = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)


@dataclass(slots=True)
class StageFakes:
    """What a stage of the content run is given (`app.context.StageContext`), without
    the rest of a content run, and what an adapter that reads a source is given
    (`app.context.FetchContext`). A test may replace any part of it."""

    http: ImplementsHttp
    pages: ImplementsPageReader
    llm: ImplementsLlm
    embeddings: ImplementsEmbeddings
    browser: ImplementsBrowser | None
    clock: ImplementsClock
    ids: ImplementsIds
    database: ImplementsDatabase
    adapters: Mapping[str, ImplementsSourceAdapter]
    sources: SourceRepository = field(init=False)
    items: ItemRepository = field(init=False)
    events: EventRepository = field(init=False)
    threads: ThreadRepository = field(init=False)

    def __post_init__(self) -> None:
        self.sources = SourceRepository(self.database)
        self.items = ItemRepository(self.database)
        self.events = EventRepository(self.database, self.items)
        self.threads = ThreadRepository(self.database)


class World:
    """The stages of the content run over fakes: real repositories and a real SQLite
    database, with every external system replaced. The default sources of the service
    are seeded and switched off, so only the sources a test adds are fetched.

    With a `gate` every fake waits there before it answers and the service reaches the
    database through the gate, so a schedule decides the order of the answers
    (`tests/fakes/gate.py`). `database` stays the fault injector; a test that reads
    through it while calls wait does work the gate cannot see."""

    __slots__ = (
        "_item_count",
        "adapter",
        "adapters",
        "clock",
        "ctx",
        "database",
        "embeddings",
        "http",
        "ids",
        "llm",
    )

    def __init__(
        self, *, start: datetime, database_path: str, gate: Gate | None = None
    ) -> None:
        self.clock = SteppingClock(start)
        self.ids = SequentialIds()
        self.llm = ScriptedLlm() if gate is None else GatedLlm(gate)
        self.embeddings = HashEmbeddings() if gate is None else GatedEmbeddings(gate)
        self.http = TableHttp() if gate is None else GatedHttp(gate)
        self.database = FaultyDatabase(SqliteDatabase(database_path, clock=self.clock))
        self.adapter = ScriptedAdapter() if gate is None else GatedAdapter(gate)

        # The context reads this dictionary, so a test can put its own adapter in.
        self.adapters: dict[str, ImplementsSourceAdapter] = {
            self.adapter.kind: self.adapter
        }

        self._item_count = 0

        self.ctx = StageFakes(
            http=self.http,
            pages=DirectPageReader(self.http),
            llm=self.llm,
            embeddings=self.embeddings,
            browser=None,
            clock=self.clock,
            database=(
                self.database if gate is None else GatedDatabase(self.database, gate)
            ),
            ids=self.ids,
            adapters=self.adapters,
        )

    async def add_source(
        self,
        source_id: str,
        *,
        category: SourceCategory = SourceCategory.MEDIA,
        language: Language = Language.EN,
        enabled: bool = True,
        weight: float = 1.0,
    ) -> Source:
        source = Source(
            id=source_id,
            name=f"Source {source_id}",
            category=category,
            language=language,
            enabled=enabled,
            weight=weight,
            config=RssConfig(url=f"https://{source_id}.example.org/feed"),
        )

        await self.ctx.sources.seed([source], now=self.clock.now())

        return source

    def new_items(
        self,
        source_id: str,
        count: int = 1,
        *,
        story: str | None = None,
        kind: ItemKind = ItemKind.MEDIA,
        age: timedelta = timedelta(hours=1),
    ) -> list[SourceItem]:
        """Fresh items the source will return from now on. Without `story` each item
        is a story of its own."""

        items: list[SourceItem] = []

        for _ in range(count):
            self._item_count += 1
            slug = f"post-{self._item_count:05d}"

            items.append(
                make_item(
                    source_id,
                    slug,
                    story=story or slug,
                    kind=kind,
                    published_at=self.clock.now() - age,
                )
            )

        self.adapter.add(source_id, items)

        return items

    async def close(self) -> None:
        self.database.revive()
        await self.database.close()


async def build_world(
    *,
    start: datetime = START,
    database_path: str = ":memory:",
    sources: Sequence[str] = ("alpha", "beta", "gamma"),
    gate: Gate | None = None,
) -> World:
    world = World(start=start, database_path=database_path, gate=gate)
    migrated = await world.database.migrate(stores.MIGRATIONS / "sqlite")
    assert not is_error(migrated)
    defaults = source_policy.default_sources()
    await world.ctx.sources.seed(defaults, now=world.clock.now())

    for source in defaults:
        await world.ctx.sources.set_enabled(
            source.id, enabled=False, now=world.clock.now()
        )

    for source_id in sources:
        await world.add_source(source_id)

    world.database.writes = 0
    world.database.reads = 0

    return world
