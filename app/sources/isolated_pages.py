import asyncio
from collections.abc import Sequence
from typing import override

import pydantic

from app import logging
from app import settings
from app.adapters import child
from app.context import ImplementsPageReader
from app.result import is_error
from app.sources.page import Page
from app.sources.page_worker import PagesAnswer
from app.sources.page_worker import PagesRequest

logger = logging.get_logger(__name__)

_WORKER = child.python_module("app.sources.page_worker")


class IsolatedPageReader(ImplementsPageReader):
    """Has the pages of strangers read by a process that lives for one call
    (`app/sources/page_worker.py`) and is given no secret."""

    __slots__ = ("_command",)

    def __init__(self, *, command: Sequence[str] = _WORKER) -> None:
        self._command = command

    @override
    async def read(self, urls: Sequence[str]) -> dict[str, Page]:
        request = PagesRequest(
            urls=tuple(urls),
            log_scope={
                name: str(value) for name, value in logging.current_scope().items()
            },
        )

        try:
            async with asyncio.timeout(settings.ORIGINAL_PAGES_SECONDS):
                output = await child.run(
                    self._command,
                    request=request.model_dump_json().encode(),
                    environment=settings.SOURCE_PROCESS_ENVIRONMENT,
                    max_output_bytes=settings.SOURCE_PROCESS_OUTPUT_BYTES,
                )
        except TimeoutError:
            return _nothing("deadline_exceeded")

        if is_error(output):
            return _nothing(str(output))

        try:
            answer = PagesAnswer.model_validate_json(output)
        except pydantic.ValidationError:
            return _nothing("invalid_answer")

        return {url: answer.pages[url] for url in urls if url in answer.pages}


def _nothing(reason: str) -> dict[str, Page]:
    logger.warning("Reading linked pages failed.", extra={"error": reason})

    return {}
