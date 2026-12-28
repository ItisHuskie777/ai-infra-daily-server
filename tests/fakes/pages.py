from collections.abc import Sequence
from typing import override

from app.adapters.http import ImplementsHttp
from app.context import ImplementsPageReader
from app.sources import pages
from app.sources.page import Page


class DirectPageReader(ImplementsPageReader):
    """Reads the pages in the process of the test, from its table of pages."""

    def __init__(self, http: ImplementsHttp) -> None:
        self._http = http

    @override
    async def read(self, urls: Sequence[str]) -> dict[str, Page]:
        return await pages.read_linked(self._http, urls)
