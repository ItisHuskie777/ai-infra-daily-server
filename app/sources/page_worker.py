import asyncio
import sys
from collections.abc import Mapping

from pydantic import Field

from app import logging
from app import settings
from app.adapters import child
from app.adapters import http
from app.adapters.child import Limits
from app.models import Model
from app.sources import pages
from app.sources.page import Page
from app.sources.page import json_size

logger = logging.get_logger(__name__)


class PagesRequest(Model):
    urls: tuple[str, ...]
    log_scope: dict[str, str]


class PagesAnswer(Model):
    pages: dict[str, Page] = Field(
        default_factory=dict, max_length=settings.ORIGINAL_MAX_LINKS
    )


def _fitting(pages: Mapping[str, Page]) -> dict[str, Page]:
    """Without a page that takes the place of the others in the answer."""

    fitting: dict[str, Page] = {}

    for url, page in pages.items():
        size = json_size(page)

        if size <= settings.ORIGINAL_PAGE_BYTES:
            fitting[url] = page
        else:
            logger.warning(
                "Left out a linked page that is too large.",
                extra={"url": url, "bytes": size},
            )

    return fitting


async def _answer(request: PagesRequest) -> PagesAnswer:
    client = http.create(user_agent=settings.USER_AGENT, post_origins=())

    try:
        return PagesAnswer(
            pages=_fitting(await pages.read_linked(client, request.urls))
        )
    finally:
        await client.close()


def _answer_or_nothing(request: PagesRequest) -> PagesAnswer:
    # NOTE: The boundary of the process, as in `app/sources/worker.py`.
    try:
        return asyncio.run(_answer(request))
    except MemoryError:
        child.exit_out_of_memory()
    except Exception:
        logger.exception("The process that reads pages raised.")

    return PagesAnswer()


def main() -> None:
    """Reads the pages that an article links to: a `PagesRequest` comes in at the
    standard input, a `PagesAnswer` goes out at the standard output."""

    request = PagesRequest.model_validate_json(sys.stdin.buffer.read())

    child.confine(
        Limits(
            memory_bytes=settings.SOURCE_PROCESS_MEMORY_BYTES,
            cpu_seconds=settings.SOURCE_PROCESS_CPU_SECONDS,
        )
    )

    logging.configure(level=settings.LOG_LEVEL)

    with logging.scoped(**request.log_scope):
        answer = _answer_or_nothing(request)

    sys.stdout.buffer.write(answer.model_dump_json().encode())


if __name__ == "__main__":
    main()
