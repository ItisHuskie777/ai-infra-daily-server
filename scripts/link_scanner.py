"""Opens links as the mail gateway of a company does, which follows every link of every
mail that comes in.

    uv run python -m scripts.link_scanner --paths paths.txt --result result.json \\
        --per-second 370 18100

It asks one port of the loopback address at a fixed rate, whether or not earlier pages
came, and counts a time from the moment a request should have started. It runs until it
gets SIGTERM and then writes what it saw. It speaks HTTP by itself, because a general
client needs more processor time for a page than the service that is measured."""

import argparse
import asyncio
import json
import signal
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from scripts import load_checks

_CONNECTIONS = 64
_TIMEOUT_SECONDS = 30.0


async def _open(
    path: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> str:
    writer.write(
        f"GET {path} HTTP/1.1\r\nhost: 127.0.0.1\r\naccept: text/html\r\n\r\n".encode()
    )

    head = await reader.readuntil(b"\r\n\r\n")
    status, *lines = head.decode("latin-1").split("\r\n")
    headers = dict(line.lower().split(": ", 1) for line in lines if line)
    await reader.readexactly(int(headers["content-length"]))

    return status.split(" ")[1]


class Scanner:
    """The connections of one gateway to one process of the service."""

    __slots__ = ("_answers", "_paths", "_per_second", "_port", "_seconds")

    def __init__(self, paths: Sequence[str], *, port: int, per_second: float) -> None:
        self._paths = paths
        self._port = port
        self._per_second = per_second
        self._answers: Counter[str] = Counter()
        self._seconds: list[float] = []

    async def run(self, until: asyncio.Event) -> None:
        started = time.monotonic()

        async with asyncio.TaskGroup() as group:
            for first in range(_CONNECTIONS):
                group.create_task(self._ask(first, started, until))

    async def _ask(self, first: int, started: float, until: asyncio.Event) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self._port)
        number = first

        while not until.is_set():
            wanted_at = started + number / self._per_second
            await asyncio.sleep(max(0.0, wanted_at - time.monotonic()))
            path = self._paths[number % len(self._paths)]
            number += _CONNECTIONS

            try:
                async with asyncio.timeout(_TIMEOUT_SECONDS):
                    answer = await _open(path, reader, writer)
            except (OSError, EOFError, TimeoutError) as error:
                # NOTE: A stream reports a broken connection in no other way.
                self._answers[type(error).__name__] += 1
                writer.close()
                reader, writer = await asyncio.open_connection("127.0.0.1", self._port)

                continue

            self._answers[answer] += 1
            self._seconds.append(time.monotonic() - wanted_at)

        writer.close()

    def figures(self) -> dict[str, object]:
        return {
            "per_second": self._per_second,
            "answers": dict(self._answers),
            "seconds": load_checks.distribution(self._seconds),
        }


async def _scan(scanner: Scanner) -> None:
    is_over = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, is_over.set)
    await scanner.run(is_over)


def main() -> None:
    parser = argparse.ArgumentParser(prog="link_scanner")
    parser.add_argument("port", type=int)
    parser.add_argument("--paths", type=Path, required=True, help="one on each line")
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--per-second", type=float, required=True)
    args = parser.parse_args()

    scanner = Scanner(
        args.paths.read_text("utf-8").splitlines(),
        port=args.port,
        per_second=args.per_second,
    )

    asyncio.run(_scan(scanner))
    args.result.write_text(json.dumps(scanner.figures()), "utf-8")


if __name__ == "__main__":
    main()
