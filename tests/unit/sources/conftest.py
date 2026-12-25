import asyncio

from app.adapters.browser import ImplementsBrowser
from app.adapters.database import SqliteDatabase
from app.context import Context
from app.context import ImplementsSourceAdapter
from app.models import Language
from app.models import RssConfig
from app.models import Source
from app.models import SourceCategory
from app.models import SourceConfig
from app.models import SourceItem
from app.result import OnSuccess
from tests.fakes.clock import SteppingClock
from tests.fakes.email import RecordingEmail
from tests.fakes.embeddings import HashEmbeddings
from tests.fakes.http import TableHttp
from tests.fakes.ids import SequentialIds
from tests.fakes.llm import ScriptedLlm
from tests.fakes.world import START

FEED_URL = "https://feeds.example.org/feed.xml"


def light_context(
    http: TableHttp, *, browser: ImplementsBrowser | None = None
) -> Context:
    """A context for adapter tests: an adapter uses the HTTP client, the clock and at
    most the browser, so the database is never opened and a property can build a new
    context for every generated case."""

    return Context(
        http=http,
        llm=ScriptedLlm(),
        embeddings=HashEmbeddings(),
        browser=browser,
        email=RecordingEmail(),
        clock=SteppingClock(START),
        database=SqliteDatabase(":memory:"),
        ids=SequentialIds(),
        adapters={},
    )


def make_source(
    config: SourceConfig | None = None,
    *,
    category: SourceCategory = SourceCategory.MEDIA,
    language: Language = Language.EN,
) -> Source:
    return Source(
        id="alpha",
        name="Source alpha",
        category=category,
        language=language,
        enabled=True,
        weight=1.0,
        config=config or RssConfig(url=FEED_URL),
    )


def fetch_now(
    adapter: ImplementsSourceAdapter, ctx: Context, source: Source
) -> OnSuccess[list[SourceItem]]:
    """Runs one fetch to its end from a synchronous Hypothesis test, which cannot
    await; each call gets its own event loop."""

    return asyncio.run(adapter.fetch(ctx, source))
