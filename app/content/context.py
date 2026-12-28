from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Self

from app import settings
from app.adapters import clock
from app.adapters import embeddings
from app.adapters import ids
from app.adapters import llm
from app.adapters.clock import ImplementsClock
from app.adapters.database import ImplementsDatabase
from app.adapters.embeddings import ImplementsEmbeddings
from app.adapters.ids import ImplementsIds
from app.adapters.llm import ImplementsLlm
from app.adapters.llm import TokenCounter
from app.content import source_policy
from app.content.metered_llm import MeteredLlm
from app.context import ImplementsPageReader
from app.context import ImplementsSourceAdapter
from app.repositories import EventRepository
from app.repositories import ImplementsEventRepository
from app.repositories import ImplementsItemRepository
from app.repositories import ImplementsLeaseRepository
from app.repositories import ImplementsSourceRepository
from app.repositories import ImplementsThreadRepository
from app.repositories import ItemRepository
from app.repositories import LeaseRepository
from app.repositories import SourceRepository
from app.repositories import ThreadRepository
from app.repositories.content_runs import ContentRunRepository
from app.repositories.content_runs import ImplementsContentRunRepository
from app.repositories.editions import EditionRepository
from app.repositories.editions import ImplementsEditionRepository
from app.repositories.event_summaries import EventSummaryRepository
from app.repositories.event_summaries import ImplementsEventSummaryRepository
from app.repositories.llm_usage import LlmUsageRepository
from app.repositories.pool_keywords import ImplementsPoolKeywordRepository
from app.repositories.pool_keywords import PoolKeywordRepository
from app.repositories.pool_reviews import ImplementsPoolReviewRepository
from app.repositories.pool_reviews import PoolReviewRepository
from app.repositories.story_verdicts import ImplementsStoryVerdictRepository
from app.repositories.story_verdicts import StoryVerdictRepository
from app.repositories.withdrawals import ImplementsWithdrawalRepository
from app.repositories.withdrawals import WithdrawalRepository
from app.sources.isolated_pages import IsolatedPageReader


@dataclass(frozen=True, slots=True)
class ContentContext:
    """What a content run may use. It has what strangers wrote and talks to the model,
    so it has no way to a reader, a mail or a key that signs links, and no client for
    the web: the processes that read sources and pages have that."""

    pages: ImplementsPageReader
    llm: MeteredLlm
    embeddings: ImplementsEmbeddings
    clock: ImplementsClock
    ids: ImplementsIds
    adapters: Mapping[str, ImplementsSourceAdapter]
    database: ImplementsDatabase
    # A second connection for the heartbeat of the lease, which has its own thread.
    connect: Callable[[], ImplementsDatabase]
    sources: ImplementsSourceRepository
    items: ImplementsItemRepository
    events: ImplementsEventRepository
    threads: ImplementsThreadRepository
    summaries: ImplementsEventSummaryRepository
    editions: ImplementsEditionRepository
    runs: ImplementsContentRunRepository
    keywords: ImplementsPoolKeywordRepository
    reviews: ImplementsPoolReviewRepository
    verdicts: ImplementsStoryVerdictRepository
    withdrawals: ImplementsWithdrawalRepository
    leases: ImplementsLeaseRepository

    @classmethod
    def create(
        cls,
        *,
        pages: ImplementsPageReader,
        llm: ImplementsLlm,
        tokens: TokenCounter,
        embeddings: ImplementsEmbeddings,
        clock: ImplementsClock,
        ids: ImplementsIds,
        adapters: Mapping[str, ImplementsSourceAdapter],
        connect: Callable[[], ImplementsDatabase],
    ) -> Self:
        """`tokens` is the counter that `llm` adds to."""

        database = connect()
        items = ItemRepository(database)

        return cls(
            pages=pages,
            llm=MeteredLlm(
                llm,
                tokens=tokens,
                usage=LlmUsageRepository(database),
                clock=clock,
                daily_budget=settings.LLM_DAILY_TOKEN_BUDGET,
            ),
            embeddings=embeddings,
            clock=clock,
            ids=ids,
            adapters=adapters,
            database=database,
            connect=connect,
            sources=SourceRepository(database),
            items=items,
            events=EventRepository(database, items),
            threads=ThreadRepository(database),
            summaries=EventSummaryRepository(database),
            editions=EditionRepository(database),
            runs=ContentRunRepository(database),
            keywords=PoolKeywordRepository(database),
            reviews=PoolReviewRepository(database),
            verdicts=StoryVerdictRepository(database),
            withdrawals=WithdrawalRepository(database),
            leases=LeaseRepository(database),
        )

    async def close(self) -> None:
        await self.embeddings.close()
        await self.database.close()


def default(connect: Callable[[], ImplementsDatabase]) -> ContentContext:
    tokens = TokenCounter()

    return ContentContext.create(
        pages=IsolatedPageReader(),
        llm=llm.create(
            api_key=settings.LLM_API_KEY,
            base_url=settings.LLM_BASE_URL,
            model=settings.LLM_MODEL,
            tokens=tokens,
        ),
        tokens=tokens,
        embeddings=embeddings.default(),
        clock=clock.default(),
        ids=ids.default(),
        adapters=source_policy.create_adapters(),
        connect=connect,
    )
