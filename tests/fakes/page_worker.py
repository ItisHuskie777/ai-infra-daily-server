"""The process that reads linked pages (`app/sources/page_worker.py`), started by a
test. Names resolve to this machine, and an address whose path is that of a misdeed has
it done to the process, as by a page that has taken over the parser."""

import os
import sys
from collections.abc import Sequence
from urllib.parse import urlsplit

from app import settings
from app.adapters import http
from app.adapters.http import ImplementsHttp
from app.sources import page_worker
from app.sources import pages
from app.sources.page import Page
from tests.fakes import source_worker

COMMAND = (sys.executable, "-m", "tests.fakes.page_worker")


async def _read_or_misbehave(
    http: ImplementsHttp, urls: Sequence[str]
) -> dict[str, Page]:
    misdeed = source_worker.MISDEEDS.get(urlsplit(urls[0]).path.strip("/"))

    if misdeed is None:
        return await _real(http, urls)

    page = Page(
        url="https://a.example.org/",
        title="Seen",
        description="",
        text=misdeed(),
        published=None,
        links=(),
    )

    # An answer for a page that nobody asked about comes along.
    return {urls[0]: page, "https://vendor.example.org/a": page}


_real = pages.read_linked

if __name__ == "__main__":
    http._public_addresses = source_worker._this_machine
    pages.read_linked = _read_or_misbehave

    if "TEST_CPU_SECONDS" in os.environ:
        settings.SOURCE_PROCESS_CPU_SECONDS = int(os.environ["TEST_CPU_SECONDS"])

    page_worker.main()
