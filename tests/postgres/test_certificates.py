"""The address of the documents, `sslmode=verify-full&sslrootcert=<file>`. The server of
the tests is built without TLS, so a small proxy in front speaks it."""

import asyncio
import ssl
from collections.abc import AsyncGenerator
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app import settings
from app.adapters.postgres import PostgresDatabase
from tests.fakes import certificates

pytestmark = pytest.mark.postgres


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(65_536):
        writer.write(data)
        await writer.drain()

    writer.close()


@asynccontextmanager
async def _tls_in_front_of(
    url: str, certificate: Path, key: Path
) -> AsyncGenerator[Callable[[Path], str]]:
    """Gives the address of the proxy for a client that trusts the authority."""

    parts = urlsplit(url)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # The request for TLS has eight bytes, and `S` is yes.
        await reader.readexactly(8)
        writer.write(b"S")

        try:
            await writer.start_tls(context)
        except ssl.SSLError, ConnectionError:
            writer.close()

            return

        onward = await asyncio.open_connection(parts.hostname, parts.port)
        await asyncio.gather(_copy(reader, onward[1]), _copy(onward[0], writer))

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async with server:
        yield (
            lambda authority: (
                f"postgresql://{parts.username}:{parts.password}@127.0.0.1:{port}"
                f"{parts.path}?sslmode=verify-full&sslrootcert={authority}"
            )
        )


async def test_the_documented_address_trusts_its_authority_and_no_other(
    postgres_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authority, certificate, key = certificates.make(tmp_path / "ours")
    other, _, _ = certificates.make(tmp_path / "other")

    async with _tls_in_front_of(postgres_url, certificate, key) as address:
        trusting = PostgresDatabase(address(authority), reconnect_patience_seconds=0.2)
        assert await trusting.fetch_one("SELECT 1 AS one") == {"one": 1}
        await trusting.close()

        distrusting = PostgresDatabase(address(other), reconnect_patience_seconds=0.2)

        with pytest.raises(ssl.SSLCertVerificationError):
            await distrusting.fetch_one("SELECT 1 AS one")

        monkeypatch.setattr(settings, "DATABASE_URL", address(authority))
        assert settings.require("migrate") == ()
