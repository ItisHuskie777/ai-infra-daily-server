from abc import ABC
from abc import abstractmethod
from typing import TYPE_CHECKING
from typing import Protocol
from typing import override

from app.adapters.browser import ImplementsBrowser
from app.adapters.clock import ImplementsClock
from app.adapters.http import ImplementsHttp
from app.models import Source
from app.models import SourceItem
from app.models import SourceKind
from app.result import OnSuccess

# NOTE: The process that reads one source starts with this module, some fifty times a
# run. It needs neither the model nor the database, whose packages take most of the time
# to load, and what is not there cannot be turned against the service.
if TYPE_CHECKING:
    from app.adapters.embeddings import ImplementsEmbeddings
    from app.adapters.llm import ImplementsLlm
    from app.repositories import ImplementsEventRepository
    from app.repositories import ImplementsItemRepository
    from app.repositories import ImplementsSourceRepository
    from app.repositories import ImplementsThreadRepository


class FetchContext(Protocol):
    """What reading a source takes. It holds for a process that is given nothing else,
    and a `StageContext` is one too."""

    @property
    def http(self) -> ImplementsHttp: ...

    @property
    def browser(self) -> ImplementsBrowser | None: ...

    @property
    def clock(self) -> ImplementsClock: ...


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


class ImplementsSourceReader(ImplementsSourceAdapter, ABC):
    """An adapter that does the reading itself, so it can work in a process of its
    own (`app/sources/worker.py`)."""

    @override
    @abstractmethod
    async def fetch(
        self, ctx: FetchContext, source: Source
    ) -> OnSuccess[list[SourceItem]]: ...
