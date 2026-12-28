from abc import ABC
from abc import abstractmethod
from collections.abc import Sequence
from typing import TYPE_CHECKING
from typing import Protocol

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
    from app.sources.page import Page


class FetchContext(Protocol):
    """What reading a source takes, in a process that is given nothing else."""

    @property
    def http(self) -> ImplementsHttp: ...

    @property
    def browser(self) -> ImplementsBrowser | None: ...

    @property
    def clock(self) -> ImplementsClock: ...


class ImplementsPageReader(ABC):
    @abstractmethod
    async def read(self, urls: Sequence[str]) -> dict[str, Page]:
        """By address, without the pages that could not be read."""


class StageContext(Protocol):
    """What a stage of the content run may depend on. It has no reader, key, email or
    digest in it, so a stage written against it cannot reach one. Nor has it a client
    for the web: what strangers wrote is read in other processes."""

    @property
    def pages(self) -> ImplementsPageReader: ...

    @property
    def llm(self) -> ImplementsLlm: ...

    @property
    def embeddings(self) -> ImplementsEmbeddings: ...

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


class ImplementsSourceReader(ABC):
    """Does the reading itself, in a process of its own (`app/sources/worker.py`)."""

    @property
    @abstractmethod
    def kind(self) -> SourceKind: ...

    @abstractmethod
    async def fetch(
        self, ctx: FetchContext, source: Source
    ) -> OnSuccess[list[SourceItem]]: ...
