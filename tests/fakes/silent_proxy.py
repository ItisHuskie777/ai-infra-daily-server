"""A network that loses everything without telling anybody, as after a failover or when
a firewall forgets a connection: both sides stay connected and hear nothing."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from contextlib import suppress
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

_CHUNK_BYTES = 65_536


class SilentProxy:
    def __init__(self, server_url: str) -> None:
        self._server = urlsplit(server_url)
        self._is_silent = False
        self._cut_off: set[asyncio.StreamWriter] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._port = 0

    @property
    def url(self) -> str:
        user = self._server.netloc.rpartition("@")[0]
        netloc = f"{user}@127.0.0.1:{self._port}"

        return urlunsplit(self._server._replace(netloc=netloc))

    def fall_silent(self) -> None:
        self._is_silent = True
        self._cut_off |= self._writers

    def heal(self) -> None:
        """New connections work again. Those from before stay lost."""

        self._is_silent = False

    def lead_to(self, server_url: str) -> None:
        """New connections go to another server, as after a change of an address."""

        self._server = urlsplit(server_url)

    async def _connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        there_reader, there_writer = await asyncio.open_connection(
            self._server.hostname, self._server.port
        )

        self._writers |= {writer, there_writer}

        if self._is_silent:
            self._cut_off |= {writer, there_writer}

        for source, target in ((reader, there_writer), (there_reader, writer)):
            task = asyncio.create_task(self._pass_on(source, target))
            self._tasks.add(task)

    async def _pass_on(
        self, source: asyncio.StreamReader, target: asyncio.StreamWriter
    ) -> None:
        with suppress(OSError):
            while data := await source.read(_CHUNK_BYTES):
                if target not in self._cut_off:
                    target.write(data)

        if target not in self._cut_off:
            target.close()

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()

        for writer in self._writers:
            writer.close()

        await asyncio.gather(*self._tasks, return_exceptions=True)

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[SilentProxy]:
        server = await asyncio.start_server(self._connect, "127.0.0.1", 0)
        self._port = server.sockets[0].getsockname()[1]

        try:
            yield self
        finally:
            server.close()
            await self.close()
