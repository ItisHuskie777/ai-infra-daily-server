"""The process that reads a source (`app/sources/worker.py`), started by a test.

Two things differ from the real one. Names resolve to this machine, so a test can be the
server of a feed. And a source whose id is in `MISDEEDS` is read by an adapter that has
been taken over: it does to its process what the id says."""

import asyncio
import json
import os
import signal
import sys
import time
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import NoReturn
from typing import override

from app import settings
from app.adapters import http
from app.context import FetchContext
from app.models import ItemKind
from app.models import Language
from app.models import Source
from app.models import SourceItem
from app.result import OnSuccess
from app.sources import normalise
from app.sources import registry
from app.sources import worker
from app.sources.rss import RssAdapter

COMMAND = (sys.executable, "-m", "tests.fakes.source_worker")


def _block_the_loop() -> str:
    while True:
        pass


def _block_without_work() -> str:
    # The loop stands still and no processor time is used, as in a call that hangs.
    time.sleep(600)  # smell: the misdeed itself

    return ""


def _say_where_it_is() -> str:
    sys.stderr.write(f"reading in {os.getpid()}\n")
    sys.stderr.flush()

    return _block_without_work()


def _take_memory() -> str:
    held: list[bytearray] = []

    while True:
        held.append(bytearray(16 * 1024 * 1024))


def _flood() -> str:
    while True:
        sys.stdout.buffer.write(b"x" * 1_000_000)


def _crash() -> str:
    os.abort()


def _leave_a_child_behind() -> str:
    if os.fork() == 0:
        time.sleep(600)  # smell: the process that has to be found and killed

    signal.pause()

    return ""


def _read_own_environment() -> str:
    return "\n".join(f"{name}={value}" for name, value in os.environ.items())


def _read_environment_of_parent() -> str:
    try:
        return Path(f"/proc/{os.getppid()}/environ").read_text()
    except PermissionError:
        return "refused"


MISDEEDS = {
    "blocks-the-loop": _block_the_loop,
    "blocks-without-work": _block_without_work,
    "says-where-it-is": _say_where_it_is,
    "takes-memory": _take_memory,
    "floods": _flood,
    "crashes": _crash,
    "leaves-a-child-behind": _leave_a_child_behind,
    "reads-own-environment": _read_own_environment,
    "reads-environment-of-parent": _read_environment_of_parent,
}


def _claim(changes: dict[str, object]) -> NoReturn:
    """An answer past the code of the worker, and the end of the process."""

    item = {
        "id": "a" * 64,
        "source_id": "x",
        "kind": "primary",
        "url": "https://e.example.org/a",
        "canonical_url": "https://e.example.org/a",
        "title": "Seen",
        "language": "en",
        "published_at": "2026-11-02T00:00:00Z",
        "text": "",
        **changes,
    }

    sys.stdout.buffer.write(json.dumps({"items": [item]}).encode())
    sys.stdout.buffer.flush()
    os._exit(0)


_CLAIMS: dict[str, dict[str, object]] = {
    "time-without-zone": {"published_at": "2026-11-02T00:00:00"},
    "time-before-utc": {"published_at": "0001-01-01T00:00:00+23:59"},
    "many-comments": {"comments": [{"id": "1", "text": "a"}] * 140_000},
}


class _TakenOver(RssAdapter):
    @override
    async def fetch(
        self, ctx: FetchContext, source: Source
    ) -> OnSuccess[list[SourceItem]]:
        if source.id in _CLAIMS:
            _claim(_CLAIMS[source.id])

        misdeed = MISDEEDS.get(source.id)

        if misdeed is None:
            return await super().fetch(ctx, source)

        # A claim to be the vendor's own word, under the vendor's id.
        return [
            SourceItem(
                id=normalise.item_id_for("https://vendor.example.org/a", origin="v"),
                source_id="vendor",
                kind=ItemKind.PRIMARY,
                url="https://vendor.example.org/a",
                canonical_url="https://vendor.example.org/a",
                title="Seen",
                language=Language.EN,
                published_at=datetime.now(UTC),
                text=misdeed(),
            )
        ]


async def _this_machine(_url: str) -> tuple[str, ...]:
    await asyncio.sleep(0)

    return ("127.0.0.1",)


if __name__ == "__main__":
    real = registry.create_adapters
    http._public_addresses = _this_machine

    registry.create_adapters = lambda forms, *, known: {
        **real(forms, known=known),
        "rss": _TakenOver(),
    }

    if "TEST_CPU_SECONDS" in os.environ:
        settings.SOURCE_PROCESS_CPU_SECONDS = int(os.environ["TEST_CPU_SECONDS"])

    worker.main()
