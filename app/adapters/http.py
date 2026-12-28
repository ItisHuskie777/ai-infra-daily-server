import asyncio
import ipaddress
import json
import socket
import zlib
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
# The only IPv6 addresses given to hosts of the public internet. The older forms that
# carry an IPv4 address lie outside of it, but for 6to4.
_IPV6_UNICAST = ipaddress.ip_network("2000::/3")
# Public by number and yet no host of the internet: 6to4, its relay, and the address at
# which a virtual machine in Azure finds the services of its own host.
_NEVER_CONNECTED = (
    ipaddress.ip_network("fd00:ec2::/32"),
    ipaddress.ip_network("2002::/16"),
    ipaddress.ip_network("192.88.99.0/24"),
    ipaddress.ip_network("168.63.129.16/32"),
)
# The one coding that is asked for. Servers may stack codings, and a few kilobytes in
# several layers unpack to gigabytes, so an answer in any other form is refused.
_GZIP = frozenset({"gzip", "x-gzip"})
_NO_CODING = frozenset({"", "identity"})
# The per-phase timeout never trips on a server that drips bytes; this bounds the whole
# request.
_TOTAL_TIMEOUT_FACTOR = 3


class HttpError(ServiceError):
    NETWORK = "network"
    UNREACHABLE = "unreachable"
    TIMEOUT = "timeout"
    TOO_LARGE = "too_large"
    UNREADABLE = "unreadable"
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
    __slots__ = ("_client", "_post_origins", "_private_origins")

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        post_origins: Collection[str] = (),
        private_origins: Collection[str] = (),
    ) -> None:
        """`post_origins` are the providers of the configuration, the only addresses
        that may be private, and only for a POST: what is read with GET comes from
        feeds and pages, which could otherwise name a provider's address.

        `private_origins` may be inside the network for every request. They are for a
        client that is given no address by a stranger."""

        self._client = client
        self._post_origins = frozenset(filter(None, map(_origin, post_origins)))
        self._private_origins = frozenset(filter(None, map(_origin, private_origins)))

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
            addresses = await self._checked_addresses(current)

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

    async def _checked_addresses(self, url: str) -> OnSuccess[tuple[str, ...]]:
        is_private_allowed = _origin(url) in self._private_origins

        addresses = await (
            _configured_addresses(url) if is_private_allowed else _public_addresses(url)
        )

        if addresses:
            return addresses

        # NOTE: No address is also what a URL that is not a web link and a host that
        # does not resolve give, so the message names none of the three as the cause.
        logger.warning(
            "Refused a request to a URL with no public address.", extra={"url": url}
        )

        return HttpError.FORBIDDEN_ADDRESS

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
                "accept-encoding": "gzip",
                "host": target.netloc.decode("ascii"),
                # NOTE: Connections are pooled by address, and one address serves many
                # sites behind a CDN; a reused connection would carry the wrong
                # certificate name.
                "connection": "close",
            },
            timeout=timeout_seconds,
            extensions={"sni_hostname": target.raw_host.decode("ascii")},
        )

        return await self._exchanged(request, url=url, timeout_seconds=timeout_seconds)

    async def _exchanged(
        self, request: httpx.Request, *, url: str, timeout_seconds: float
    ) -> OnSuccess[HttpResponse]:
        """UNREACHABLE says that no connection was made, so nothing was sent."""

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
                "HTTP connection failed.",
                extra={"url": url, "address": request.url.host},
            )

            return HttpError.UNREACHABLE
        except httpx.TimeoutException, TimeoutError:
            logger.warning("HTTP request timed out.", extra={"url": url})

            return HttpError.TIMEOUT
        except httpx.HTTPError:
            logger.warning("HTTP request failed.", extra={"url": url})

            return HttpError.NETWORK

        if body is HttpError.TOO_LARGE:
            logger.warning("HTTP response too large.", extra={"url": url})

            return body

        if is_error(body):
            logger.warning("HTTP response in an unreadable coding.", extra={"url": url})

            return body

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

        request = self._client.build_request(
            "POST",
            url,
            json=payload,
            headers={**(headers or {}), "accept-encoding": "gzip"},
            timeout=timeout_seconds,
        )

        response = await self._exchanged(
            request, url=url, timeout_seconds=timeout_seconds
        )

        if response is HttpError.UNREACHABLE:
            logger.warning("HTTP request failed.", extra={"url": url})

        return response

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

        addresses = await self._checked_addresses(url)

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


async def _read_capped(response: httpx.Response) -> OnSuccess[bytes]:
    """The body, unpacked here and not by the client: the client unpacks a whole chunk
    in memory before anyone can count what came out."""

    coding = response.headers.get("content-encoding", "").strip().lower()

    if coding not in _GZIP | _NO_CODING:
        return HttpError.UNREADABLE

    inflater = zlib.decompressobj(wbits=31) if coding in _GZIP else None
    limit = settings.MAX_RESPONSE_BYTES
    body = bytearray()
    received = 0

    # NOTE: The stream itself, since `aiter_raw` refuses a response made in a test.
    async for chunk in _stream_of(response):
        received += len(chunk)

        if received > limit:
            return HttpError.TOO_LARGE

        if inflater is None:
            body += chunk
        else:
            try:
                # NOTE: One byte more than may come, and never 0, which means no limit.
                body += inflater.decompress(chunk, limit - len(body) + 1)
            except zlib.error:
                return HttpError.UNREADABLE

        if len(body) > limit:
            return HttpError.TOO_LARGE

    return bytes(body)


def _stream_of(response: httpx.Response) -> httpx.AsyncByteStream:
    stream = response.stream
    assert isinstance(stream, httpx.AsyncByteStream)

    return stream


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


async def _public_addresses(url: str) -> tuple[str, ...]:
    """The addresses the host resolves to, or none when the URL is not a web link, does
    not resolve, or resolves to any address that is not on the public internet."""

    addresses = await _resolved(url)

    return addresses if all(map(_is_public, addresses)) else ()


async def _configured_addresses(url: str) -> tuple[str, ...]:
    """As above, for a host that the operator lets be inside the network. The addresses
    at which a machine finds itself or the services of its own cloud stay refused,
    except that a URL may name this machine."""

    addresses = await _resolved(url)
    is_loopback_allowed = urlsplit(url).hostname in settings.LOOPBACK_HOSTS

    if all(
        _is_host(address, is_loopback_allowed=is_loopback_allowed)
        for address in addresses
    ):
        return addresses

    return ()


async def _resolved(url: str) -> tuple[str, ...]:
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

    return tuple(dict.fromkeys(str(entry[4][0]) for entry in found))


def _plain(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """The IPv4 address where an IPv6 one only carries it."""

    parsed = ipaddress.ip_address(address)

    if isinstance(parsed, ipaddress.IPv6Address) and (
        parsed in _NAT64 or parsed.ipv4_mapped is not None
    ):
        return ipaddress.IPv4Address(int(parsed) & 0xFFFFFFFF)

    return parsed


def _is_never_connected(
    parsed: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    return any(
        parsed.version == network.version and parsed in network
        for network in _NEVER_CONNECTED
    )


def _is_host(address: str, *, is_loopback_allowed: bool) -> bool:
    parsed = _plain(address)

    if parsed.is_loopback:
        return is_loopback_allowed

    return not (
        _is_never_connected(parsed)
        or parsed.is_link_local
        or parsed.is_multicast
        or parsed.is_unspecified
        or parsed.is_reserved
    )


def _is_public(address: str) -> bool:
    """A unicast address on the public internet. `is_global` alone also accepts
    multicast groups, the retired site-local addresses and several forms that reach
    whatever IPv4 address their last bytes name, which can be a private one."""

    parsed = _plain(address)

    if _is_never_connected(parsed):
        return False

    if isinstance(parsed, ipaddress.IPv6Address):
        return parsed.is_global and parsed in _IPV6_UNICAST

    return parsed.is_global and not parsed.is_multicast


def create(
    *,
    user_agent: str,
    post_origins: Collection[str] = (),
    private_origins: Collection[str] = (),
    ca_file: str = "",
) -> HttpxClient:
    """`ca_file` has certificates that are believed besides the public ones."""

    context = httpx.create_ssl_context(trust_env=False)

    if ca_file != "":
        context.load_verify_locations(cafile=ca_file)

    # NOTE: `get` follows redirects itself, hop by hop; a POST carries an API key and
    # is never redirected. A proxy named in the environment would resolve the names
    # again and so undo the check of the addresses.
    client = httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        verify=context,
        headers={"user-agent": user_agent},
        limits=httpx.Limits(max_connections=settings.SOURCE_FETCH_CONCURRENCY * 2),
    )

    return HttpxClient(
        client, post_origins=post_origins, private_origins=private_origins
    )


def default() -> ImplementsHttp:
    return create(
        user_agent=settings.USER_AGENT,
        post_origins=(settings.EMAIL_PROVIDER_BASE_URL,),
    )
