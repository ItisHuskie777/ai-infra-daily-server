"""Has a source read that never ends, as the content run would, until it is killed."""

import asyncio

from app import settings
from app.adapters import child
from app.sources.worker import Request
from tests.fakes import source_worker
from tests.unit.sources.conftest import make_source


async def _main() -> None:
    source = make_source().model_copy(update={"id": "says-where-it-is"})
    request = Request(source=source, known=frozenset(), log_scope={})

    await child.run(
        source_worker.COMMAND,
        request=request.model_dump_json().encode(),
        environment={**settings.SOURCE_PROCESS_ENVIRONMENT, "PYTHONPATH": "."},
        max_output_bytes=1_000,
    )


if __name__ == "__main__":
    asyncio.run(_main())
