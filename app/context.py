from abc import ABC
from abc import abstractmethod
from typing import Protocol

from app.adapters.browser import ImplementsBrowser
from app.adapters.clock import ImplementsClock
from app.adapters.embeddings import ImplementsEmbeddings
from app.adapters.http import ImplementsHttp
from app.adapters.llm import ImplementsLlm
from app.models import Source
from app.models import SourceItem
from app.models import SourceKind
from app.repositories import ImplementsEventRepository
from app.repositories import ImplementsItemRepository
from app.repositories import ImplementsSourceRepository
from app.repositories import ImplementsThreadRepository
from app.result import OnSuccess


class StageContext(Protocol):
    """What a stage of the content run may depend on. It has no reader, key, email or
    digest in it, so a stage written against it cannot reach one."""

    @property
    def http(self) -> ImplementsHttp: ...

    @property
    def llm(self) -> ImplementsLlm: ...

    @property
    def embeddings(self) -> ImplementsEmbeddings: ...

    @property
    def browser(self) -> ImplementsBrowser | None: ...

    @property
    def clock(self) -> ImplementsClock: ...

    @property
    def sources(self) -> ImplementsSourceRepository: ...

    @property
    def items(self) -> ImplementsItemRepository: ...

    @property
    def events(self) -> ImplementsEventRepository: ...

    @property
    def threads(self) -> ImplementsThreadRepository: ...


class ImplementsSourceAdapter(ABC):
    """One per source kind. `fetch` returns the newest items the source currently
    exposes, or the reason it cannot run (missing cookie, browser or config) before
    doing any I/O; the caller caps, dedupes and records health. It is declared here
    because it and the context refer to each other."""

    @property
    @abstractmethod
    def kind(self) -> SourceKind: ...

    @abstractmethod
    async def fetch(
        self, ctx: StageContext, source: Source
    ) -> OnSuccess[list[SourceItem]]: ...
