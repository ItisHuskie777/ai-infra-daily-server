import asyncio
import json
import re
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import override

import pydantic

from app.adapters.database import ImplementsDatabase
from app.adapters.llm import TokenCounter
from app.content import run
from app.content import source_policy
from app.content.context import ContentContext
from app.content.run import ContentRunResult
from app.models import ItemKind
from app.models import Language
from app.models import RssConfig
from app.models import Source
from app.models import SourceCategory
from app.models import SourceItem
from app.result import OnSuccess
from tests.fakes.adapters import ScriptedAdapter
from tests.fakes.adapters import make_item
from tests.fakes.clock import SteppingClock
from tests.fakes.embeddings import HashEmbeddings
from tests.fakes.http import TableHttp
from tests.fakes.ids import SequentialIds
from tests.fakes.llm import _EVENT_ID
from tests.fakes.llm import GROUPS
from tests.fakes.llm import SCORE_SHEET
from tests.fakes.llm import SUMMARY
from tests.fakes.llm import Reply
from tests.fakes.llm import ScriptedLlm
from tests.fakes.pages import DirectPageReader
from tests.fakes.stores import OpenDatabase

# One of every four sections, so an edition of a few events passes the gate.
_TOPICS = ("models", "policy", "agents", "business")
# More than `EDITION_MIN_ENTRIES`.
FULL_EDITION = 24


def score_in_four_sections(user: str) -> Reply:
    return {
        "scores": [
            {
                "event_id": event_id,
                "relevance": 0.7,
                "rationale": "scripted",
                "topics": [_TOPICS[position % len(_TOPICS)]],
            }
            for position, event_id in enumerate(_EVENT_ID.findall(user))
        ]
    }


def numbers_of(user: str, title: str) -> list[int]:
    """The numbers under which the prompt of the review lists the entries whose titles
    hold `title`."""

    return [
        int(number)
        for number, line in re.findall(r"(?m)^\[(\d+)\](.*)$", user)
        if title in line
    ]


class PausingLlm(ScriptedLlm):
    """With `is_pausing` set, a call for a summary says that it was `reached` and then
    waits for `resume`, as a process does that the system has suspended."""

    __slots__ = ("is_pausing", "reached", "resume")

    def __init__(self) -> None:
        super().__init__()
        self.is_pausing = False
        self.reached = asyncio.Event()
        self.resume = asyncio.Event()

    @override
    async def complete_json[M: pydantic.BaseModel](
        self,
        *,
        system: str,
        user: str,
        schema: type[M],
        temperature: float = 0.2,
    ) -> OnSuccess[M]:
        if self.is_pausing and schema.__name__ == SUMMARY:
            self.reached.set()
            await self.resume.wait()

        return await super().complete_json(
            system=system, user=user, schema=schema, temperature=temperature
        )


class ContentWorld:
    """A process that runs `aid content`: a real `ContentContext` over the test's
    database, with every external system replaced. Two worlds on one database are two
    processes. The clock starts at the real time, since the database has its own."""

    def __init__(self, connect: OpenDatabase, *, name: str = "first") -> None:
        self.clock = SteppingClock(datetime.now(UTC))
        self.llm = PausingLlm()
        self.llm.on(SCORE_SHEET, score_in_four_sections)
        self.llm.on(GROUPS, lambda _: {"same_story": []})
        self.tokens = TokenCounter()
        self.http = TableHttp()
        self.embeddings = HashEmbeddings()
        self.adapter = ScriptedAdapter()
        self._item_count = 0

        self.ctx = ContentContext.create(
            pages=DirectPageReader(self.http),
            llm=self.llm,
            tokens=self.tokens,
            embeddings=self.embeddings,
            clock=self.clock,
            ids=SequentialIds(name),
            adapters={self.adapter.kind: self.adapter},
            connect=connect,
        )

    @property
    def database(self) -> ImplementsDatabase:
        return self.ctx.database

    async def prepare(self) -> None:
        """Seeds one source, `alpha`, and switches the default ones off."""

        now = self.clock.now()
        defaults = source_policy.default_sources()

        await self.ctx.sources.seed(
            [source.model_copy(update={"enabled": False}) for source in defaults],
            now=now,
        )

        await self.add_source("alpha")

    async def add_source(
        self, source_id: str, *, category: SourceCategory = SourceCategory.MEDIA
    ) -> None:
        source = Source(
            id=source_id,
            name=f"Source {source_id}",
            category=category,
            language=Language.EN,
            enabled=True,
            weight=1.0,
            config=RssConfig(url=f"https://{source_id}.example.org/feed"),
        )

        await self.ctx.sources.seed([source], now=self.clock.now())

    def publish_items(
        self,
        count: int = 1,
        *,
        source_id: str = "alpha",
        story: str | None = None,
        title: str | None = None,
        kind: ItemKind = ItemKind.MEDIA,
    ) -> list[SourceItem]:
        """Without `story` each item is a story of its own."""

        items: list[SourceItem] = []

        for _ in range(count):
            self._item_count += 1
            slug = f"{source_id}-{self._item_count:03d}"

            items.append(
                make_item(
                    source_id,
                    slug,
                    story=story or slug,
                    title=title,
                    kind=kind,
                    published_at=self.clock.now() - timedelta(hours=1),
                )
            )

        self.adapter.add(source_id, items)

        return items

    async def run(
        self, *, dry_run: bool = False, deadline: asyncio.Timeout | None = None
    ) -> ContentRunResult:
        return await run.run_content(self.ctx, dry_run=dry_run, deadline=deadline)

    async def rows(self, sql: str) -> list[dict[str, object]]:
        return [dict(row) for row in await self.database.fetch_all(sql)]

    async def editions(self) -> list[tuple[object, object]]:
        """The id and the state of each."""

        rows = await self.rows("SELECT id, state FROM editions ORDER BY id")

        return [(row["id"], row["state"]) for row in rows]

    async def detail_of(self, run_id: str) -> dict[str, object]:
        rows = await self.database.fetch_all(
            "SELECT detail FROM runs WHERE id = ?", (run_id,)
        )

        detail: dict[str, object] = json.loads(str(rows[0]["detail"]))

        return detail

    async def close(self) -> None:
        await self.ctx.close()
