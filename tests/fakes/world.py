from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from datetime import timedelta

from app import settings
from app.adapters.database import SqliteDatabase
from app.context import Context
from app.context import ImplementsSourceAdapter
from app.models import ItemKind
from app.models import Language
from app.models import RssConfig
from app.models import Source
from app.models import SourceCategory
from app.models import SourceItem
from app.pipeline import run
from app.pipeline.run import RunOutcome
from app.result import is_error
from app.sources import seeds
from tests.fakes.adapters import ScriptedAdapter
from tests.fakes.adapters import make_item
from tests.fakes.clock import SteppingClock
from tests.fakes.database import FaultyDatabase
from tests.fakes.email import RecordingEmail
from tests.fakes.embeddings import HashEmbeddings
from tests.fakes.gate import Gate
from tests.fakes.gate import GatedAdapter
from tests.fakes.gate import GatedDatabase
from tests.fakes.gate import GatedEmail
from tests.fakes.gate import GatedEmbeddings
from tests.fakes.gate import GatedHttp
from tests.fakes.gate import GatedLlm
from tests.fakes.http import TableHttp
from tests.fakes.ids import SequentialIds
from tests.fakes.llm import ScriptedLlm

# A Monday, 09:00 UTC, which is 09:00 in London (winter time): one hour after the
# delivery hour in `tests/test.env`.
START = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)


class World:
    """The whole service over fakes: a real `Context`, real repositories and a real
    SQLite database, with every external system replaced. The default sources of the
    service are seeded and switched off, so only the sources a test adds are fetched.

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
        "email",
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
        self.email = RecordingEmail() if gate is None else GatedEmail(gate)
        self.embeddings = HashEmbeddings() if gate is None else GatedEmbeddings(gate)
        self.http = TableHttp() if gate is None else GatedHttp(gate)
        self.database = FaultyDatabase(SqliteDatabase(database_path, clock=self.clock))
        self.adapter = ScriptedAdapter() if gate is None else GatedAdapter(gate)

        # The context reads this dictionary, so a test can put its own adapter in.
        self.adapters: dict[str, ImplementsSourceAdapter] = {
            self.adapter.kind: self.adapter
        }

        self._item_count = 0

        self.ctx = Context(
            http=self.http,
            llm=self.llm,
            embeddings=self.embeddings,
            browser=None,
            email=self.email,
            clock=self.clock,
            database=(
                self.database if gate is None else GatedDatabase(self.database, gate)
            ),
            ids=self.ids,
            adapters=self.adapters,
        )

    async def run(self, *, force: bool = False, dry_run: bool = False) -> RunOutcome:
        return await run.run_pipeline(
            self.ctx,
            adapters=self.ctx.adapters,
            force=force,
            dry_run=dry_run,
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
        await self.ctx.close()


async def build_world(
    *,
    start: datetime = START,
    database_path: str = ":memory:",
    sources: Sequence[str] = ("alpha", "beta", "gamma"),
    gate: Gate | None = None,
) -> World:
    world = World(start=start, database_path=database_path, gate=gate)
    migrated = await world.ctx.database.migrate(settings.MIGRATIONS_DIRECTORY)
    assert not is_error(migrated)
    await seeds.seed_default_sources(world.ctx)

    for source in await world.ctx.sources.list_all():
        await world.ctx.sources.set_enabled(
            source.id, enabled=False, now=world.clock.now()
        )

    for source_id in sources:
        await world.add_source(source_id)

    world.database.writes = 0
    world.database.reads = 0

    return world
