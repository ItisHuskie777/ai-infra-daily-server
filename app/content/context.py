from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Self

from app import settings
from app.adapters import browser
from app.adapters import clock
from app.adapters import embeddings
from app.adapters import http
from app.adapters import ids
from app.adapters import llm
from app.adapters.browser import ImplementsBrowser
from app.adapters.clock import ImplementsClock
from app.adapters.database import ImplementsDatabase
from app.adapters.embeddings import ImplementsEmbeddings
from app.adapters.http import ImplementsHttp
from app.adapters.ids import ImplementsIds
from app.adapters.llm import ImplementsLlm
from app.adapters.llm import TokenCounter
from app.content import source_policy
from app.content.metered_llm import MeteredLlm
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
from app.repositories.withdrawals import ImplementsWithdrawalRepository
from app.repositories.withdrawals import WithdrawalRepository


@dataclass(frozen=True, slots=True)
class ContentContext:
    """What a content run may use. It reads pages of strangers and talks to the model,
    so it has no way to a reader, a mail or a key that signs links."""

    http: ImplementsHttp
    llm: MeteredLlm
    embeddings: ImplementsEmbeddings
    # None when no source that needs one may be used.
    browser: ImplementsBrowser | None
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
    withdrawals: ImplementsWithdrawalRepository
    leases: ImplementsLeaseRepository

    @classmethod
    def create(
        cls,
        *,
        http: ImplementsHttp,
        llm: ImplementsLlm,
        tokens: TokenCounter,
        embeddings: ImplementsEmbeddings,
        browser: ImplementsBrowser | None,
        clock: ImplementsClock,
        ids: ImplementsIds,
        adapters: Mapping[str, ImplementsSourceAdapter],
        connect: Callable[[], ImplementsDatabase],
    ) -> Self:
        """`tokens` is the counter that `llm` adds to."""

        database = connect()
        items = ItemRepository(database)

        return cls(
            http=http,
            llm=MeteredLlm(
                llm,
                tokens=tokens,
                usage=LlmUsageRepository(database),
                clock=clock,
                daily_budget=settings.LLM_DAILY_TOKEN_BUDGET,
            ),
            embeddings=embeddings,
            browser=browser,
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
            withdrawals=WithdrawalRepository(database),
            leases=LeaseRepository(database),
        )

    async def close(self) -> None:
        if self.browser is not None:
            await self.browser.close()

        await self.embeddings.close()
        await self.http.close()
        await self.database.close()


def default(connect: Callable[[], ImplementsDatabase]) -> ContentContext:
    # NOTE: Nothing a feed names may reach a provider of the service, so this client is
    # given no exempt address. The model has a client of its own.
    http_client = http.create(user_agent=settings.USER_AGENT, post_origins=())
    tokens = TokenCounter()

    return ContentContext.create(
        http=http_client,
        llm=llm.create(
            api_key=settings.LLM_API_KEY,
            base_url=settings.LLM_BASE_URL,
            model=settings.LLM_MODEL,
            tokens=tokens,
        ),
        tokens=tokens,
        embeddings=embeddings.default(),
        browser=browser.default() if source_policy.cookies_in_use() else None,
        clock=clock.default(),
        ids=ids.default(),
        adapters=source_policy.create_adapters(http_client),
        connect=connect,
    )
