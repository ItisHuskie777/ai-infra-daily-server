import asyncio
import ipaddress
import json
import socket
from abc import ABC
from abc import abstractmethod
from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from typing import override
from urllib.parse import urlencode
from urllib.parse import urljoin
from urllib.parse import urlsplit

import httpx

from app import logging
from app import settings
from app.models import Model
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error

logger = logging.get_logger(__name__)

_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_CREDENTIAL_HEADERS = frozenset({"authorization", "cookie"})
_MAX_ADDRESSES_TRIED = 3
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
# The per-phase timeout never trips on a server that drips bytes; this bounds the whole
# request.
_TOTAL_TIMEOUT_FACTOR = 3


class HttpError(ServiceError):
    NETWORK = "network"
    UNREACHABLE = "unreachable"
    TIMEOUT = "timeout"
    TOO_LARGE = "too_large"
    FORBIDDEN_ADDRESS = "forbidden_address"
    TOO_MANY_REDIRECTS = "too_many_redirects"

    @override
    def service(self) -> str:
        return "http"


class HttpResponse(Model):
    status: int
    url: str
    headers: dict[str, str]
    body: bytes

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


class ImplementsHttp(ABC):
    """Any HTTP status is returned as a response; only transport failures are errors."""

    @abstractmethod
    async def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = settings.SOURCE_FETCH_TIMEOUT_SECONDS,
    ) -> OnSuccess[HttpResponse]: ...

    @abstractmethod
    async def post_json(
        self,
        url: str,
        payload: object,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = settings.SOURCE_FETCH_TIMEOUT_SECONDS,
    ) -> OnSuccess[HttpResponse]: ...

    @abstractmethod
    async def close(self) -> None: ...


class ImplementsFormPost(ABC):
    """Apart from `ImplementsHttp` because only a token request needs a form."""

    @abstractmethod
    async def post_form(
        self,
        url: str,
        fields: Mapping[str, str],
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = settings.SOURCE_FETCH_TIMEOUT_SECONDS,
    ) -> OnSuccess[HttpResponse]: ...


class HttpxClient(ImplementsHttp, ImplementsFormPost):
    __slots__ = ("_client", "_post_origins")

    def __init__(
        self, client: httpx.AsyncClient, *, post_origins: Collection[str] = ()
    ) -> None:
        """`post_origins` are the providers of the configuration, the only addresses
        that may be private, and only for a POST: what is read with GET comes from
        feeds and pages, which could otherwise name a provider's address."""

        self._client = client
        self._post_origins = frozenset(filter(None, map(_origin, post_origins)))

    @override
    async def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = settings.SOURCE_FETCH_TIMEOUT_SECONDS,
    ) -> OnSuccess[HttpResponse]:
        """Follows redirects one hop at a time, refusing any hop to a private address
        and any oversized body, since source URLs come from feeds. A redirect to
        another site is asked for without the credentials of the first."""

        current = url

        for _ in range(_MAX_REDIRECTS + 1):
            addresses = await _checked_addresses(current)

            if is_error(addresses):
                return addresses

            response = await self._send_pinned(
                "GET",
                current,
                addresses,
                headers=headers,
                timeout_seconds=timeout_seconds,
            )

            if is_error(response) or response.status not in _REDIRECT_STATUSES:
                return response

            location = response.headers.get("location")

            if location is None:
                return response

            current = urljoin(current, location)

            if _origin(current) != _origin(url):
                headers = _without_credentials(headers or {})

        logger.warning("HTTP redirects did not end.", extra={"url": url})

        return HttpError.TOO_MANY_REDIRECTS

    async def _send_pinned(
        self,
        method: str,
        url: str,
        addresses: Sequence[str],
        *,
        headers: Mapping[str, str] | None,
        timeout_seconds: float,
        content: bytes | None = None,
    ) -> OnSuccess[HttpResponse]:
        """Connects to the addresses that were checked, one after another until one
        answers. Letting the client resolve the name again would let a hostile DNS
        server answer with a private address the second time."""

        for address in addresses[:_MAX_ADDRESSES_TRIED]:
            # NOTE: Only a connection that was never made is tried elsewhere, so a
            # POST cannot arrive twice.
            response = await self._send_once(
                method,
                url,
                address,
                headers=headers,
                timeout_seconds=timeout_seconds,
                content=content,
            )

            if response is not HttpError.UNREACHABLE:
                return response

        # NOTE: Each refused connection was a debug line; the request as a whole
        # failed, and that is what the caller is told.
        logger.warning("HTTP request failed.", extra={"url": url})

        return HttpError.NETWORK

    async def _send_once(
        self,
        method: str,
        url: str,
        address: str,
        *,
        headers: Mapping[str, str] | None,
        timeout_seconds: float,
        content: bytes | None,
    ) -> OnSuccess[HttpResponse]:
        target = httpx.URL(url)

        request = self._client.build_request(
            method,
            target.copy_with(host=address),
            content=content,
            headers={
                **(headers or {}),
                "host": target.netloc.decode("ascii"),
                # NOTE: Connections are pooled by address, and one address serves many
                # sites behind a CDN; a reused connection would carry the wrong
                # certificate name.
                "connection": "close",
            },
            timeout=timeout_seconds,
            extensions={"sni_hostname": target.raw_host.decode("ascii")},
        )

        try:
            async with asyncio.timeout(timeout_seconds * _TOTAL_TIMEOUT_FACTOR):
                response = await self._client.send(
                    request, stream=True, follow_redirects=False
                )

                try:
                    body = await _read_capped(response)
                finally:
                    await response.aclose()
        except httpx.ConnectError, httpx.ConnectTimeout:
            logger.debug(
                "HTTP connection failed.", extra={"url": url, "address": address}
            )

            return HttpError.UNREACHABLE
        except httpx.TimeoutException, TimeoutError:
            logger.warning("HTTP request timed out.", extra={"url": url})

            return HttpError.TIMEOUT
        except httpx.HTTPError:
            logger.warning("HTTP request failed.", extra={"url": url})

            return HttpError.NETWORK

        if body is None:
            logger.warning("HTTP response too large.", extra={"url": url})

            return HttpError.TOO_LARGE

        return HttpResponse(
            status=response.status_code,
            url=url,
            headers={key.lower(): value for key, value in response.headers.items()},
            body=body,
        )

    @override
    async def post_json(
        self,
        url: str,
        payload: object,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = settings.SOURCE_FETCH_TIMEOUT_SECONDS,
    ) -> OnSuccess[HttpResponse]:
        if _origin(url) not in self._post_origins:
            return await self._post_checked(
                url,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(),
                headers={"content-type": "application/json", **(headers or {})},
                timeout_seconds=timeout_seconds,
            )

        try:
            response = await self._client.post(
                url, json=payload, headers=dict(headers or {}), timeout=timeout_seconds
            )
        except httpx.TimeoutException:
            logger.warning("HTTP request timed out.", extra={"url": url})

            return HttpError.TIMEOUT
        except httpx.HTTPError:
            logger.warning("HTTP request failed.", extra={"url": url})

            return HttpError.NETWORK

        return _to_response(response)

    @override
    async def post_form(
        self,
        url: str,
        fields: Mapping[str, str],
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = settings.SOURCE_FETCH_TIMEOUT_SECONDS,
    ) -> OnSuccess[HttpResponse]:
        return await self._post_checked(
            url,
            urlencode(fields).encode(),
            headers={
                "content-type": "application/x-www-form-urlencoded",
                **(headers or {}),
            },
            timeout_seconds=timeout_seconds,
        )

    async def _post_checked(
        self,
        url: str,
        content: bytes,
        *,
        headers: Mapping[str, str],
        timeout_seconds: float,
    ) -> OnSuccess[HttpResponse]:
        """Like `get`, without following a redirect: the body and the headers of a POST
        belong to the address they were written for."""

        addresses = await _checked_addresses(url)

        if is_error(addresses):
            return addresses

        return await self._send_pinned(
            "POST",
            url,
            addresses,
            headers=headers,
            timeout_seconds=timeout_seconds,
            content=content,
        )

    @override
    async def close(self) -> None:
        await self._client.aclose()


async def _read_capped(response: httpx.Response) -> bytes | None:
    chunks: list[bytes] = []
    size = 0

    async for chunk in response.aiter_bytes():
        size += len(chunk)

        if size > settings.MAX_RESPONSE_BYTES:
            return None

        chunks.append(chunk)

    return b"".join(chunks)


async def is_public_url(url: str) -> bool:
    """Whether `get` would connect to the host now. It asks again at every fetch."""

    return len(await _public_addresses(url)) > 0


def _without_credentials(headers: Mapping[str, str]) -> dict[str, str]:
    return {
        name: value
        for name, value in headers.items()
        if name.lower() not in _CREDENTIAL_HEADERS
    }


def _origin(url: str) -> str | None:
    """Scheme, host and port; None for what is not a web address."""

    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        # NOTE: urlsplit raises on a malformed host or port and has no other form.
        return None

    if parts.scheme not in _DEFAULT_PORTS or parts.hostname is None:
        return None

    return f"{parts.scheme}://{parts.hostname}:{port or _DEFAULT_PORTS[parts.scheme]}"


async def _checked_addresses(url: str) -> OnSuccess[tuple[str, ...]]:
    addresses = await _public_addresses(url)

    if addresses:
        return addresses

    # NOTE: No address is also what a URL that is not a web link and a host that does
    # not resolve give, so the message names none of the three causes as the one.
    logger.warning(
        "Refused a request to a URL with no public address.", extra={"url": url}
    )

    return HttpError.FORBIDDEN_ADDRESS


async def _public_addresses(url: str) -> tuple[str, ...]:
    """The addresses the host resolves to, or none when the URL is not a web link, does
    not resolve, or resolves to any address that is not on the public internet."""

    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        # NOTE: urlsplit raises on a malformed host or port; links come from feeds
        # and pages, so a malformed one is refused like any other bad address.
        return ()

    if parts.scheme not in _DEFAULT_PORTS or parts.hostname is None:
        return ()

    try:
        found = await asyncio.get_running_loop().getaddrinfo(
            parts.hostname,
            port or _DEFAULT_PORTS[parts.scheme],
            type=socket.SOCK_STREAM,
        )
    except OSError, UnicodeError:
        # NOTE: getaddrinfo has no non-raising form; an unresolvable host is refused.
        return ()

    addresses = tuple(dict.fromkeys(str(entry[4][0]) for entry in found))

    if not all(_is_public(address) for address in addresses):
        return ()

    return addresses


def _is_public(address: str) -> bool:
    """A unicast address on the public internet. `is_global` alone also accepts
    multicast groups and NAT64 addresses, and a NAT64 address reaches whatever IPv4
    address its last four bytes name, which can be a private one."""

    parsed = ipaddress.ip_address(address)

    if isinstance(parsed, ipaddress.IPv6Address) and parsed in _NAT64:
        parsed = ipaddress.IPv4Address(int(parsed) & 0xFFFFFFFF)

    return parsed.is_global and not parsed.is_multicast


def _to_response(response: httpx.Response) -> HttpResponse:
    return HttpResponse(
        status=response.status_code,
        url=str(response.url),
        headers={key.lower(): value for key, value in response.headers.items()},
        body=response.content,
    )


def create(*, user_agent: str, post_origins: Collection[str]) -> HttpxClient:
    # NOTE: `get` follows redirects itself, hop by hop; a POST carries an API key and
    # is never redirected. A proxy named in the environment would resolve the names
    # again and so undo the check of the addresses.
    client = httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        headers={"user-agent": user_agent},
        limits=httpx.Limits(max_connections=settings.SOURCE_FETCH_CONCURRENCY * 2),
    )

    return HttpxClient(client, post_origins=post_origins)


def default() -> ImplementsHttp:
    return create(
        user_agent=settings.USER_AGENT,
        post_origins=(settings.EMAIL_PROVIDER_BASE_URL, settings.LLM_BASE_URL),
    )
