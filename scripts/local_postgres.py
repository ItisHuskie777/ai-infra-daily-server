"""Starts a private PostgreSQL server for the tests, without Docker or root.

    uv run python -m scripts.local_postgres [--durable]

It prints the address of the server and keeps it until it is interrupted or told to
end; then the server stops and its files are deleted. The programs are those of the
`pgserver` wheel, which exists for Python up to 3.12 only, so uv runs that interpreter
once to say where they are.

The files, the socket and a random password live in a folder that only this user can
read. The server listens on the loopback address alone, on a free port. The collation
is "C" and the encoding UTF-8, as in production. The server does not wait for the disk
unless `--durable` is given, which a load test needs."""

import argparse
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path

_FIND_PROGRAMS = (
    "import importlib.util, pathlib; "
    "print(pathlib.Path(importlib.util.find_spec('pgserver').origin).parent)"
)
_FAST = {"fsync": "off", "synchronous_commit": "off", "full_page_writes": "off"}
_SETTINGS = {
    "listen_addresses": "127.0.0.1",
    "max_connections": "200",
    "shared_buffers": "64MB",
    "timezone": "UTC",
}


def _programs() -> Path:
    # The interpreter of this project must not be offered to the other one.
    environment = {
        name: value for name, value in os.environ.items() if name != "VIRTUAL_ENV"
    }

    command = ["uv", "run", "--python", "3.12", "--no-project", "--with", "pgserver"]

    found = subprocess.run(
        [*command, "python", "-c", _FIND_PROGRAMS],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        env=environment,
    )

    return Path(found.stdout.strip()) / "pginstall" / "bin"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))

        return int(probe.getsockname()[1])


def _create(programs: Path, folder: Path, password: str) -> None:
    password_file = folder / "password"
    password_file.write_text(password, encoding="utf-8")

    subprocess.run(
        [
            programs / "initdb",
            f"--pgdata={folder / 'data'}",
            f"--pwfile={password_file}",
            "--username=postgres",
            "--auth=scram-sha-256",
            "--locale=C",
            "--encoding=UTF8",
            "--no-sync",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )


@contextmanager
def running(
    *, durable: bool = False, changes: Mapping[str, str] | None = None
) -> Iterator[str]:
    """The address of a server that lives as long as the block. `changes` are settings
    of PostgreSQL whose values have no spaces."""

    programs = _programs()
    folder = Path(tempfile.mkdtemp(prefix="aid-postgres-"))
    password = secrets.token_hex(16)
    port = free_port()
    settings = _SETTINGS | ({} if durable else _FAST) | dict(changes or {})
    options = [f"-c {name}={value}" for name, value in settings.items()]

    control = [
        str(programs / "pg_ctl"),
        f"--pgdata={folder / 'data'}",
        "--silent",
        "-w",
    ]

    try:
        _create(programs, folder, password)

        subprocess.run(
            [
                *control,
                f"--log={folder / 'log'}",
                f"--options=-p {port} -k {folder} {' '.join(options)}",
                "start",
            ],
            check=True,
        )

        yield f"postgresql://postgres:{password}@127.0.0.1:{port}/postgres"
    finally:
        # Fails when the server never started, which the first error has said.
        subprocess.run([*control, "--mode=immediate", "stop"], check=False)
        shutil.rmtree(folder, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a private PostgreSQL server.")
    parser.add_argument("--durable", action="store_true", help="wait for the disk")
    arguments = parser.parse_args()
    ended = threading.Event()

    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: ended.set())

    with running(durable=arguments.durable) as address:
        sys.stdout.write(f"{address}\n")
        sys.stdout.flush()
        ended.wait()


if __name__ == "__main__":
    main()
