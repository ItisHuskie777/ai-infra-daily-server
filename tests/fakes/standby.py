"""A primary and its streaming standby here, for tests that lose the first."""

import asyncio
import contextlib
import os
import signal
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import asyncpg

from scripts import local_postgres

# The replication of a stopped sender must not end by itself during a test.
_PRIMARY = {"wal_sender_timeout": "0"}


@dataclass(frozen=True)
class Pair:
    # Superuser addresses of the database `postgres` on each server.
    primary_url: str
    standby_url: str
    _standby: Path
    _programs: Path

    async def make_synchronous(self) -> None:
        connection = await asyncpg.connect(self.primary_url)

        try:
            await connection.execute("ALTER SYSTEM SET synchronous_standby_names = '*'")

            await connection.execute("SELECT pg_reload_conf()")

            while (  # noqa: ASYNC110  # The server has no event for this.
                await connection.fetchval("SELECT sync_state FROM pg_stat_replication")
                != "sync"
            ):
                # smell: as above.
                await asyncio.sleep(0.05)
        finally:
            await connection.close()

    async def catch_up(self) -> None:
        """Returns once the standby shows all that the primary has now."""

        primary = await asyncpg.connect(self.primary_url)
        other = await asyncpg.connect(self.standby_url)

        try:
            written = await primary.fetchval("SELECT pg_current_wal_lsn()::text")

            while not await other.fetchval(  # noqa: ASYNC110  # As above.
                "SELECT pg_last_wal_replay_lsn() >= $1::text::pg_lsn", written
            ):
                # smell: as above.
                await asyncio.sleep(0.05)
        finally:
            await other.close()
            await primary.close()

    async def stop_replicating(self) -> None:
        """The standby falls behind from now on, as over a slow network."""

        connection = await asyncpg.connect(self.primary_url)

        try:
            sender = await connection.fetchval("SELECT pid FROM pg_stat_replication")
        finally:
            await connection.close()

        os.kill(sender, signal.SIGSTOP)

    async def lose_the_primary(self) -> None:
        """All its processes at once, as when the machine loses its power."""

        connection = await asyncpg.connect(self.primary_url)

        try:
            data = await connection.fetchval("SHOW data_directory")
        finally:
            await connection.close()

        for process in _processes(Path(data)):
            # One that served a connection can have ended since they were listed.
            with contextlib.suppress(ProcessLookupError):
                os.kill(process, signal.SIGKILL)

    def promote(self) -> None:
        subprocess.run(
            [*_control(self._programs, self._standby), "promote"], check=True
        )


def _processes(data: Path) -> list[int]:
    server = int((data / "postmaster.pid").read_text().splitlines()[0])
    children = Path(f"/proc/{server}/task/{server}/children").read_text().split()

    return [server, *map(int, children)]


def _control(programs: Path, data: Path) -> list[str | Path]:
    return [programs / "pg_ctl", f"--pgdata={data}", "--silent", "-w"]


@contextmanager
def pair() -> Iterator[Pair]:
    programs = local_postgres._programs()

    with (
        local_postgres.running(changes=_PRIMARY) as primary,
        TemporaryDirectory(prefix="aid-standby-") as folder,
    ):
        data = Path(folder, "data")
        port = local_postgres._free_port()
        server = urlsplit(primary)
        netloc = f"{server.netloc.rpartition(':')[0]}:{port}"

        subprocess.run(
            [
                programs / "pg_basebackup",
                f"--dbname={primary}",
                f"--pgdata={data}",
                "--write-recovery-conf",
                "--wal-method=stream",
                "--checkpoint=fast",
            ],
            check=True,
        )

        options = f"-p {port} -k {folder} -c listen_addresses=127.0.0.1"
        control = _control(programs, data)

        subprocess.run(
            [
                *control,
                f"--log={folder}/log",
                f"--options={options} -c max_connections=200",
                "start",
            ],
            check=True,
        )

        try:
            yield Pair(primary, server._replace(netloc=netloc).geturl(), data, programs)
        finally:
            subprocess.run([*control, "--mode=immediate", "stop"], check=False)
