"""When a request may be called unsent. A mail that is taken for unsent goes out again
under another key, so a wrong answer here gives every reader of a batch two digests. The
sockets are real, since the answer depends on what the HTTP library does with them."""

import asyncio
import socket
from collections.abc import AsyncGenerator
from collections.abc import Awaitable
from collections.abc import Callable
from contextlib import asynccontextmanager

import pytest

from app.adapters import http
from app.adapters.http import HttpError
from app.adapters.http import HttpResponse

type Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]

_ANSWER = b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\n{}"


@asynccontextmanager
async def _listening(handler: Handler) -> AsyncGenerator[int]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0)

    yield server.sockets[0].getsockname()[1]

    server.close()


async def _ask(origin: str, *, times: int = 1) -> list[object]:
    """What becomes of each request, over one pool of connections."""

    client = http.create(user_agent="test", post_origins=[origin])
    answers: list[object] = []

    for _ in range(times):
        answer = await client.post_json(f"{origin}/emails/batch", [], timeout_seconds=2)
        answers.append(answer.status if isinstance(answer, HttpResponse) else answer)

    await client.close()

    return answers


async def _request(reader: asyncio.StreamReader) -> None:
    await reader.readuntil(b"\r\n\r\n")
    await reader.readexactly(2)


class TestNeverSent:
    @pytest.mark.parametrize("scheme", ["http", "https"])
    async def test_a_port_that_refuses(self, scheme: str) -> None:
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            port = taken.getsockname()[1]

        assert await _ask(f"{scheme}://127.0.0.1:{port}") == [HttpError.UNREACHABLE]

    async def test_a_name_that_does_not_resolve(self) -> None:
        assert await _ask("http://nowhere.invalid") == [HttpError.UNREACHABLE]

    async def test_a_handshake_that_fails_has_carried_no_request(self) -> None:
        received = bytearray()

        async def hang_up(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            received.extend(await reader.read(100_000))
            writer.close()

        async with _listening(hang_up) as port:
            answers = await _ask(f"https://127.0.0.1:{port}")

        assert answers == [HttpError.UNREACHABLE]
        assert received.startswith(b"\x16\x03")
        assert b"emails" not in received


class TestMayHaveBeenSent:
    async def test_a_connection_that_ends_during_the_request(self) -> None:
        async def cut(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            await reader.read(10)
            writer.transport.abort()

        async with _listening(cut) as port:
            assert await _ask(f"http://127.0.0.1:{port}") == [HttpError.NETWORK]

    async def test_a_connection_from_the_pool_that_ends_during_the_next_request(
        self,
    ) -> None:
        async def answer_once(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            await _request(reader)
            writer.write(_ANSWER)
            await reader.read(10)
            writer.transport.abort()

        async with _listening(answer_once) as port:
            answers = await _ask(f"http://127.0.0.1:{port}", times=2)

        assert answers == [200, HttpError.NETWORK]

    async def test_a_request_without_an_answer(self) -> None:
        async def hang_up(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            await _request(reader)
            writer.close()

        async with _listening(hang_up) as port:
            assert await _ask(f"http://127.0.0.1:{port}") == [HttpError.NETWORK]
