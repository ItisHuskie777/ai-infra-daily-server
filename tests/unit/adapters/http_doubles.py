"""What the tests of the HTTP adapter and of its log records share: a client over a
handler in place of the network, and name resolution from a table.

They were in `test_http.py`, and `test_adapter_logs.py` imported them from there.
Planted fault 08 deletes `test_http.py` to see the traceability gate fail, and with
that import the unit tests failed first, at collection."""

import asyncio
import socket
from collections.abc import Callable
from collections.abc import Sequence

import httpx
import pytest

from app.adapters.http import HttpxClient

type Handler = Callable[[httpx.Request], httpx.Response]

PUBLIC = "93.184.216.34"


def client_over(
    handler: Handler, *, post_origins: Sequence[str] = ("https://api.example",)
) -> HttpxClient:
    """`https://api.example` stands for a configured provider."""

    return HttpxClient(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        post_origins=post_origins,
    )


def resolve_to(
    monkeypatch: pytest.MonkeyPatch, table: dict[str, Sequence[str]]
) -> None:
    """Replaces name resolution on the running loop; a name not in the table does not
    resolve."""

    async def getaddrinfo(
        host: str, port: int, **_: object
    ) -> list[tuple[object, object, int, str, tuple[str, int]]]:
        if host not in table:
            raise socket.gaierror("no such host")

        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
            for address in table[host]
        ]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)
