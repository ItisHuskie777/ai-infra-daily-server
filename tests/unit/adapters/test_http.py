"""Category partition over address classes for `_public_addresses` (S2), and boundary
values on the redirect limit and the body cap of `HttpxClient.get`.

The address check decides on a class of address, so one literal per class is enough
and no DNS query leaves the machine. Redirects are driven through
`httpx.MockTransport`, which shows exactly which addresses the client tried to reach.
"""

import asyncio
import gzip
import ipaddress
import socket
import tracemalloc
import zlib
from collections.abc import AsyncGenerator

import httpx
import pytest

from app import settings
from app.adapters import http
from app.adapters import llm
from app.adapters.http import HttpError
from app.adapters.http import HttpResponse
from app.adapters.http import HttpxClient
from app.result import is_error
from tests.instrumentation import logs
from tests.unit.adapters.http_doubles import PUBLIC
from tests.unit.adapters.http_doubles import client_over
from tests.unit.adapters.http_doubles import resolve_to

# NOTE: `ipaddress` offers these lists only under private names. They are what
# `is_global` is computed from, so they are the partition the address check uses.
NOT_PUBLIC_BLOCKS = (
    *ipaddress.IPv4Address._constants._private_networks,
    ipaddress.IPv4Address._constants._public_network,
    ipaddress.IPv4Address._constants._multicast_network,
    *ipaddress.IPv6Address._constants._private_networks,
    ipaddress.IPv6Address._constants._multicast_network,
    ipaddress.ip_network("64:ff9b::/96"),
)
OTHER_PUBLIC = "93.184.216.35"


@pytest.mark.requirement("S2")
class TestPublicAddresses:
    @pytest.mark.parametrize(
        "url",
        [
            "ftp://93.184.216.34/file",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "gopher://93.184.216.34/",
            "//93.184.216.34/path",
            "93.184.216.34/path",
            "",
        ],
    )
    async def test_a_url_that_is_not_a_web_link_has_no_address(self, url: str) -> None:
        assert await http._public_addresses(url) == ()

    @pytest.mark.parametrize("url", ["http://", "https:///path", "http://:80/"])
    async def test_a_url_without_a_host_has_no_address(self, url: str) -> None:
        assert await http._public_addresses(url) == ()

    @pytest.mark.parametrize(
        "host",
        [
            "10.0.0.1",
            "10.255.255.255",
            "172.16.0.1",
            "172.31.255.255",
            "192.168.0.1",
            "192.168.255.255",
            "127.0.0.1",
            "127.255.255.254",
            "169.254.169.254",
            "0.0.0.0",
            "100.64.0.1",
            "198.18.0.1",
            "192.0.2.1",
            "240.0.0.1",
            "255.255.255.255",
            "[::1]",
            "[::]",
            "[fe80::1]",
            "[fc00::1]",
            "[fd12:3456:789a::1]",
            "[::ffff:10.0.0.1]",
            "[::ffff:127.0.0.1]",
            "[2001:db8::1]",
            "[2002:a00:1::1]",
            "192.0.0.1",
            "192.0.0.170",
            "198.51.100.1",
            "203.0.113.1",
            "[64:ff9b:1::1]",
            "[100::1]",
            "[2001::1]",
            "[3fff::1]",
        ],
    )
    async def test_an_address_inside_a_network_is_refused(self, host: str) -> None:
        assert await http._public_addresses(f"http://{host}/") == ()

    @pytest.mark.parametrize(
        "host",
        ["2130706433", "0x7f.1", "127.1", "017700000001"],
    )
    async def test_a_loopback_address_in_another_notation_is_refused(
        self, host: str
    ) -> None:
        assert await http._public_addresses(f"http://{host}/") == ()

    @pytest.mark.parametrize(
        ("host", "address"),
        [
            ("93.184.216.34", "93.184.216.34"),
            ("8.8.8.8", "8.8.8.8"),
            ("[2606:2800:220:1::]", "2606:2800:220:1::"),
        ],
    )
    async def test_a_public_literal_is_returned(self, host: str, address: str) -> None:
        assert await http._public_addresses(f"https://{host}/x") == (address,)

    async def test_the_scheme_is_matched_without_regard_to_case(self) -> None:
        assert await http._public_addresses(f"HTTP://{PUBLIC}/") == (PUBLIC,)

    @pytest.mark.parametrize("edge", ["172.15.255.255", "172.32.0.1", "11.0.0.1"])
    async def test_the_address_next_to_a_private_range_is_public(
        self, edge: str
    ) -> None:
        assert await http._public_addresses(f"http://{edge}/") == (edge,)

    @pytest.mark.parametrize("host", ["[64:ff9b::a00:1]", "[64:ff9b::7f00:1]"])
    async def test_a_nat64_address_of_a_private_address_is_refused(
        self, host: str
    ) -> None:
        assert await http._public_addresses(f"http://{host}/") == ()

    @pytest.mark.parametrize(
        "host", ["224.0.0.1", "239.255.255.250", "[ff02::1]", "[ff0e::1]"]
    )
    async def test_a_multicast_address_is_refused(self, host: str) -> None:
        assert await http._public_addresses(f"http://{host}/") == ()

    def test_every_block_that_is_not_public_has_a_refused_literal(self) -> None:
        """The partition, checked by counting. The classes are the blocks the address
        registries set aside, as the standard library lists them, and each must hold
        one of the literals of the three tests above."""

        refused = [
            ipaddress.ip_address(str(host).strip("[]"))
            for test in (
                self.test_an_address_inside_a_network_is_refused,
                self.test_a_nat64_address_of_a_private_address_is_refused,
                self.test_a_multicast_address_is_refused,
            )
            for mark in getattr(test, "pytestmark", [])
            for host in mark.args[1]
        ]

        without = [
            str(block)
            for block in NOT_PUBLIC_BLOCKS
            if not any(
                address.version == block.version and address in block
                for address in refused
            )
        ]

        assert len(NOT_PUBLIC_BLOCKS) == 29
        assert without == []

    async def test_a_name_that_does_not_resolve_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        resolve_to(monkeypatch, {})

        assert await http._public_addresses("https://nowhere.example/") == ()

    async def test_a_name_resolving_to_public_addresses_returns_them_in_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        resolve_to(monkeypatch, {"site.example": [PUBLIC, OTHER_PUBLIC, PUBLIC]})

        found = await http._public_addresses("https://site.example/")

        assert found == (PUBLIC, OTHER_PUBLIC)

    @pytest.mark.parametrize(
        "addresses",
        [["10.0.0.1"], [PUBLIC, "10.0.0.1"], ["127.0.0.1", PUBLIC]],
    )
    async def test_one_private_address_among_the_answers_refuses_the_name(
        self, monkeypatch: pytest.MonkeyPatch, addresses: list[str]
    ) -> None:
        resolve_to(monkeypatch, {"rebind.example": addresses})

        assert await http._public_addresses("https://rebind.example/") == ()

    @pytest.mark.parametrize(
        ("url", "port"),
        [
            ("http://site.example/", 80),
            ("https://site.example/", 443),
            ("https://site.example:8443/", 8443),
        ],
    )
    async def test_the_port_asked_for_follows_the_scheme_or_the_url(
        self, monkeypatch: pytest.MonkeyPatch, url: str, port: int
    ) -> None:
        asked: list[tuple[str, int, object]] = []

        async def getaddrinfo(
            host: str, port: int, **options: object
        ) -> list[tuple[object, object, int, str, tuple[str, int]]]:
            asked.append((host, port, options.get("type")))

            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, port))]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)

        await http._public_addresses(url)

        assert asked == [("site.example", port, socket.SOCK_STREAM)]

    @pytest.mark.parametrize(
        "url", ["http://93.184.216.34:99999/", "http://[::1", "http://[zz]/"]
    )
    async def test_a_malformed_url_is_refused_without_raising(self, url: str) -> None:
        assert await http._public_addresses(url) == ()


def redirect_to(location: str, status: int = 302) -> httpx.Response:
    return httpx.Response(status, headers={"location": location})


@pytest.mark.requirement("S2")
class TestGetRedirects:
    async def test_a_plain_response_is_returned_with_lower_case_headers(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"X-Thing": "Value"}, content=b"body")

        response = await client_over(handler).get(f"http://{PUBLIC}/page")

        assert isinstance(response, HttpResponse)
        assert response.status == 200
        assert response.url == f"http://{PUBLIC}/page"
        assert response.headers["x-thing"] == "Value"
        assert response.body == b"body"
        assert response.ok

    @pytest.mark.parametrize("status", [404, 500, 304, 300])
    async def test_a_status_that_is_not_a_redirect_is_returned_as_it_is(
        self, status: int
    ) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)

            return httpx.Response(status, headers={"location": f"http://{PUBLIC}/b"})

        response = await client_over(handler).get(f"http://{PUBLIC}/a")

        assert isinstance(response, HttpResponse)
        assert response.status == status
        assert not response.ok
        assert len(requests) == 1

    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    async def test_every_redirect_status_is_followed(self, status: int) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/start":
                return redirect_to(f"http://{OTHER_PUBLIC}/end", status)

            return httpx.Response(200, content=b"arrived")

        response = await client_over(handler).get(f"http://{PUBLIC}/start")

        assert isinstance(response, HttpResponse)
        assert response.status == 200
        assert response.url == f"http://{OTHER_PUBLIC}/end"

    async def chain(self, hops: int) -> tuple[object, list[str]]:
        """A server that redirects `hops` times and then answers 200."""

        paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            paths.append(request.url.path)
            step = int(request.url.path.removeprefix("/"))

            if step < hops:
                return redirect_to(f"http://{PUBLIC}/{step + 1}")

            return httpx.Response(200, content=b"end")

        return await client_over(handler).get(f"http://{PUBLIC}/0"), paths

    async def test_five_redirects_are_followed(self) -> None:
        response, paths = await self.chain(5)

        assert isinstance(response, HttpResponse)
        assert response.status == 200
        assert response.url == f"http://{PUBLIC}/5"
        assert paths == ["/0", "/1", "/2", "/3", "/4", "/5"]

    async def test_a_sixth_redirect_is_refused(self) -> None:
        response, paths = await self.chain(6)

        assert response is HttpError.TOO_MANY_REDIRECTS
        assert paths == ["/0", "/1", "/2", "/3", "/4", "/5"]

    @pytest.mark.parametrize(
        "private",
        [
            "http://10.0.0.1/admin",
            "http://127.0.0.1:8000/api/runs",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "file:///etc/passwd",
        ],
    )
    async def test_a_redirect_to_a_private_address_is_refused_and_never_requested(
        self, private: str
    ) -> None:
        requested: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested.append(str(request.url))

            return redirect_to(private)

        response = await client_over(handler).get(f"http://{PUBLIC}/start")

        assert response is HttpError.FORBIDDEN_ADDRESS
        assert requested == [f"http://{PUBLIC}/start"]

    async def test_a_private_first_address_is_refused_without_any_request(self) -> None:
        requested: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested.append(str(request.url))

            return httpx.Response(200)

        response = await client_over(handler).get("http://192.168.1.1/")

        assert response is HttpError.FORBIDDEN_ADDRESS
        assert requested == []

    async def test_a_relative_location_is_resolved_against_the_current_url(
        self,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/a/b":
                return redirect_to("../c?x=1")

            return httpx.Response(200)

        response = await client_over(handler).get(f"http://{PUBLIC}/a/b")

        assert isinstance(response, HttpResponse)
        assert response.url == f"http://{PUBLIC}/c?x=1"

    async def test_a_redirect_without_a_location_is_returned(self) -> None:
        response = await client_over(lambda _request: httpx.Response(302)).get(
            f"http://{PUBLIC}/"
        )

        assert isinstance(response, HttpResponse)
        assert response.status == 302

    async def test_the_request_goes_to_the_checked_address_under_the_original_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        resolve_to(monkeypatch, {"site.example": [PUBLIC]})
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)

            return httpx.Response(200)

        response = await client_over(handler).get(
            "https://site.example/feed?page=2", headers={"accept": "text/xml"}
        )

        assert isinstance(response, HttpResponse)
        assert response.url == "https://site.example/feed?page=2"
        (request,) = seen
        assert request.method == "GET"
        assert request.url.host == PUBLIC
        assert request.url.path == "/feed"
        assert request.url.query == b"page=2"
        assert request.headers["host"] == "site.example"
        assert request.headers["connection"] == "close"
        assert request.headers["accept"] == "text/xml"
        assert request.extensions["sni_hostname"] == "site.example"

    async def test_each_phase_of_the_request_has_the_timeout_asked_for(self) -> None:
        """The total time is cut at three timeouts; a connect or a read that stalls
        must give up after one."""

        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)

            return httpx.Response(200)

        await client_over(handler).get(f"http://{PUBLIC}/", timeout_seconds=7.5)

        (request,) = seen

        assert request.extensions["timeout"] == {
            "connect": 7.5,
            "read": 7.5,
            "write": 7.5,
            "pool": 7.5,
        }

    async def test_the_host_header_keeps_a_port_that_is_not_the_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        resolve_to(monkeypatch, {"site.example": [PUBLIC]})
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)

            return httpx.Response(200)

        await client_over(handler).get("https://site.example:8443/")

        assert seen[0].headers["host"] == "site.example:8443"
        assert seen[0].url.port == 8443
        assert seen[0].extensions["sni_hostname"] == "site.example"


class TestGetFailures:
    async def test_an_unreachable_first_address_falls_to_the_next(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        resolve_to(monkeypatch, {"site.example": [PUBLIC, OTHER_PUBLIC]})
        tried: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            tried.append(request.url.host)

            if request.url.host == PUBLIC:
                raise httpx.ConnectError("refused")

            return httpx.Response(200, content=b"second")

        response = await client_over(handler).get("http://site.example/")

        assert isinstance(response, HttpResponse)
        assert response.body == b"second"
        assert tried == [PUBLIC, OTHER_PUBLIC]

    async def test_a_connect_timeout_also_falls_to_the_next_address(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        resolve_to(monkeypatch, {"site.example": [PUBLIC, OTHER_PUBLIC]})

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == PUBLIC:
                raise httpx.ConnectTimeout("slow")

            return httpx.Response(204)

        response = await client_over(handler).get("http://site.example/")

        assert isinstance(response, HttpResponse)
        assert response.status == 204

    async def test_at_most_three_addresses_are_tried(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        addresses = [f"93.184.216.{last}" for last in range(1, 6)]
        resolve_to(monkeypatch, {"site.example": addresses})
        tried: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            tried.append(request.url.host)

            raise httpx.ConnectError("refused")

        response = await client_over(handler).get("http://site.example/")

        assert response is HttpError.NETWORK
        assert tried == addresses[:3]

    async def test_a_server_error_on_the_first_address_is_not_retried_elsewhere(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        resolve_to(monkeypatch, {"site.example": [PUBLIC, OTHER_PUBLIC]})
        tried: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            tried.append(request.url.host)

            return httpx.Response(503)

        response = await client_over(handler).get("http://site.example/")

        assert isinstance(response, HttpResponse)
        assert response.status == 503
        assert tried == [PUBLIC]

    @pytest.mark.parametrize(
        ("raised", "expected"),
        [
            (httpx.ReadTimeout("slow"), HttpError.TIMEOUT),
            (httpx.WriteTimeout("slow"), HttpError.TIMEOUT),
            (httpx.PoolTimeout("slow"), HttpError.TIMEOUT),
            (TimeoutError(), HttpError.TIMEOUT),
            (httpx.ReadError("reset"), HttpError.NETWORK),
            (httpx.RemoteProtocolError("garbage"), HttpError.NETWORK),
        ],
    )
    async def test_a_transport_failure_becomes_an_error_value(
        self, raised: Exception, expected: HttpError
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise raised

        assert await client_over(handler).get(f"http://{PUBLIC}/") is expected

    async def test_a_request_slower_than_three_timeouts_is_cut_off(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(5)  # smell: the server that never answers

            return httpx.Response(200)

        client = HttpxClient(httpx.AsyncClient(transport=httpx.MockTransport(handler)))

        response = await client.get(f"http://{PUBLIC}/", timeout_seconds=0.01)

        assert response is HttpError.TIMEOUT

    async def test_a_body_of_exactly_the_limit_is_accepted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "MAX_RESPONSE_BYTES", 100)

        response = await client_over(
            lambda _request: httpx.Response(200, content=b"x" * 100)
        ).get(f"http://{PUBLIC}/")

        assert isinstance(response, HttpResponse)
        assert len(response.body) == 100

    async def test_a_body_one_byte_over_the_limit_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "MAX_RESPONSE_BYTES", 100)

        response = await client_over(
            lambda _request: httpx.Response(200, content=b"x" * 101)
        ).get(f"http://{PUBLIC}/")

        assert response is HttpError.TOO_LARGE

    async def test_an_empty_body_is_accepted(self) -> None:
        response = await client_over(lambda _request: httpx.Response(200)).get(
            f"http://{PUBLIC}/"
        )

        assert isinstance(response, HttpResponse)
        assert response.body == b""

    async def test_an_oversized_redirect_body_stops_the_chain(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "MAX_RESPONSE_BYTES", 10)

        response = await client_over(
            lambda _request: httpx.Response(
                302, headers={"location": "/next"}, content=b"y" * 11
            )
        ).get(f"http://{PUBLIC}/")

        assert response is HttpError.TOO_LARGE


def _coded(coding: str, body: bytes) -> HttpxClient:
    async def stream() -> AsyncGenerator[bytes]:
        yield body

    # As a stream, since the client library unpacks a body it is given whole.
    return client_over(
        lambda _: httpx.Response(
            200, headers={"content-encoding": coding}, content=stream()
        )
    )


class TestCompressedBodies:
    async def test_gzip_is_asked_for_and_unpacked(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers["accept-encoding"])

            return httpx.Response(200)

        await client_over(handler).get(f"http://{PUBLIC}/")
        response = await _coded("gzip", gzip.compress(b"news")).get(f"http://{PUBLIC}/")

        assert seen == ["gzip"]
        assert isinstance(response, HttpResponse)
        assert response.body == b"news"

    @pytest.mark.parametrize(("size", "is_read"), [(100_000, True), (100_001, False)])
    async def test_the_limit_counts_what_comes_out(
        self, monkeypatch: pytest.MonkeyPatch, size: int, is_read: bool
    ) -> None:
        monkeypatch.setattr(settings, "MAX_RESPONSE_BYTES", 100_000)
        client = _coded("gzip", gzip.compress(bytes(size)))

        response = await client.get(f"http://{PUBLIC}/")

        assert (response is HttpError.TOO_LARGE) is not is_read

    async def test_a_small_body_that_unpacks_to_gigabytes_takes_no_memory(self) -> None:
        packer = zlib.compressobj(9, zlib.DEFLATED, 31)
        megabyte = bytes(1_000_000)
        packed = b"".join(packer.compress(megabyte) for _ in range(300))
        client = _coded("gzip", packed + packer.flush())
        tracemalloc.start()

        try:
            response = await client.get(f"http://{PUBLIC}/")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert response is HttpError.TOO_LARGE
        assert peak < 4 * settings.MAX_RESPONSE_BYTES

    @pytest.mark.parametrize("coding", ["gzip, gzip", "br", "deflate", "gzip,identity"])
    async def test_any_other_coding_is_refused_unread(self, coding: str) -> None:
        body = gzip.compress(gzip.compress(b"news"))

        response = await _coded(coding, body).get(f"http://{PUBLIC}/")

        assert response is HttpError.UNREADABLE

    async def test_a_body_that_is_not_what_it_says_is_refused(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        response = await _coded("gzip", b"plain").get(f"http://{PUBLIC}/")

        assert response is HttpError.UNREADABLE

        assert logs.interface_record(
            caplog, "HTTP response in an unreadable coding."
        ) == {"url": f"http://{PUBLIC}/"}


class TestAddresses:
    @pytest.mark.parametrize(
        "address",
        [
            "::127.0.0.1",
            "::ffff:127.0.0.1",
            "::ffff:0:127.0.0.1",
            "64:ff9b::a00:1",
            "64:ff9b:1::a00:1",
            "2002:7f00:1::",
            "2002:808:808::",
            "fec0::1",
            "fe80::1",
            "5f00::1",
            "192.88.99.1",
            "168.63.129.16",
            "::ffff:168.63.129.16",
            "100.100.100.200",
            "224.0.0.1",
            "ff0e::1",
        ],
    )
    def test_what_is_no_host_of_the_internet_is_refused(self, address: str) -> None:
        assert not http._is_public(address)

    @pytest.mark.parametrize(
        "address", ["8.8.8.8", "::ffff:8.8.8.8", "2606:4700::1111", "64:ff9b::808:808"]
    )
    def test_a_host_of_the_internet_is_accepted(self, address: str) -> None:
        assert http._is_public(address)


class TestPostJson:
    async def test_the_payload_and_headers_are_sent_and_the_reply_returned(
        self,
    ) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)

            return httpx.Response(201, headers={"X-Id": "7"}, content=b'{"id":"abc"}')

        response = await client_over(handler).post_json(
            "https://api.example/emails", {"to": ["a"]}, headers={"x-key": "k"}
        )

        assert isinstance(response, HttpResponse)
        assert response.status == 201
        assert response.url == "https://api.example/emails"
        assert response.headers["x-id"] == "7"
        assert response.text == '{"id":"abc"}'
        assert seen[0].method == "POST"
        assert seen[0].content == b'{"to":["a"]}'
        assert seen[0].headers["x-key"] == "k"
        assert seen[0].headers["content-type"] == "application/json"

    async def test_a_redirect_is_returned_and_not_followed(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)

            return redirect_to("https://elsewhere.example/")

        client = HttpxClient(
            httpx.AsyncClient(
                transport=httpx.MockTransport(handler), follow_redirects=False
            ),
            post_origins=("https://api.example",),
        )

        response = await client.post_json("https://api.example/emails", {})

        assert isinstance(response, HttpResponse)
        assert response.status == 302
        assert len(requests) == 1

    @pytest.mark.parametrize(
        ("raised", "expected"),
        [
            (httpx.ReadTimeout("slow"), HttpError.TIMEOUT),
            # These two say that nothing was sent.
            (httpx.ConnectTimeout("slow"), HttpError.UNREACHABLE),
            (httpx.ConnectError("refused"), HttpError.UNREACHABLE),
            (httpx.ReadError("reset"), HttpError.NETWORK),
        ],
    )
    async def test_a_transport_failure_becomes_an_error_value(
        self, raised: Exception, expected: HttpError
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise raised

        response = await client_over(handler).post_json("https://api.example/", {})

        assert response is expected

    async def test_an_answer_that_never_ends_is_cut_off(self) -> None:
        """Each byte resets the timeout of a read, so that alone never trips."""

        async def drip() -> AsyncGenerator[bytes]:
            while True:
                yield b"."
                await asyncio.sleep(0.005)  # smell: a server that drips

        client = client_over(lambda _: httpx.Response(200, content=drip()))

        async with asyncio.timeout(5):
            response = await client.post_json(
                "https://api.example/", {}, timeout_seconds=0.02
            )

        assert response is HttpError.TIMEOUT

    async def test_an_answer_over_the_limit_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "MAX_RESPONSE_BYTES", 100)
        client = client_over(lambda _: httpx.Response(200, content=b"x" * 101))

        response = await client.post_json("https://api.example/", {})

        assert response is HttpError.TOO_LARGE


class TestHttpResponse:
    @pytest.mark.parametrize(
        ("status", "ok"),
        [(199, False), (200, True), (299, True), (300, False), (404, False)],
    )
    def test_ok_covers_the_two_hundreds_only(self, status: int, ok: bool) -> None:
        response = HttpResponse(status=status, url="u", headers={}, body=b"")

        assert response.ok is ok

    def test_text_replaces_bytes_that_are_not_utf8(self) -> None:
        response = HttpResponse(
            status=200, url="u", headers={}, body=b"caf\xc3\xa9\xff"
        )

        assert response.text == "café�"


class TestDefaultClient:
    async def test_the_default_client_sends_the_user_agent_and_follows_nothing(
        self,
    ) -> None:
        client = http.default()

        try:
            assert isinstance(client, HttpxClient)
            assert client._client.headers["user-agent"] == settings.USER_AGENT
            assert client._client.follow_redirects is False
        finally:
            await client.close()

    async def test_close_closes_the_underlying_client(self) -> None:
        inner = httpx.AsyncClient(transport=httpx.MockTransport(httpx.Response))
        client = HttpxClient(inner)

        await client.close()

        assert inner.is_closed


def test_every_http_error_names_its_service() -> None:
    assert {error.service() for error in HttpError} == {"http"}
    assert all(is_error(error) for error in HttpError)


class TestPostGuard:
    """Decision D6: a POST is checked like a GET, but for the configured providers."""

    async def test_a_post_to_a_private_address_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)

            return httpx.Response(200)

        resolve_to(monkeypatch, {"inside.example": ["10.0.0.5"]})
        client = client_over(handler)

        as_json = await client.post_json("https://inside.example/x", {})
        as_form = await client.post_form("https://inside.example/x", {})

        assert as_json is HttpError.FORBIDDEN_ADDRESS
        assert as_form is HttpError.FORBIDDEN_ADDRESS
        assert requests == []

    async def test_a_post_goes_to_the_address_that_was_checked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)

            return httpx.Response(200)

        resolve_to(monkeypatch, {"forms.example": [PUBLIC]})

        reply = await client_over(handler).post_form(
            "https://forms.example/token", {"grant_type": "client credentials"}
        )

        assert isinstance(reply, HttpResponse)
        assert requests[0].url.host == PUBLIC
        assert requests[0].headers["host"] == "forms.example"
        assert requests[0].content == b"grant_type=client+credentials"

    async def test_only_the_exact_origin_of_a_provider_is_exempt_and_only_for_posts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        resolve_to(monkeypatch, {"model.example": ["10.0.0.5"]})

        client = client_over(
            lambda _: httpx.Response(200),
            post_origins=("http://model.example:8000/v1",),
        )

        exempt = await client.post_json("http://model.example:8000/v1/chat", {})
        other_port = await client.post_json("http://model.example:9000/v1/chat", {})
        fetched = await client.get("http://model.example:8000/v1/models")

        assert isinstance(exempt, HttpResponse)
        assert other_port is HttpError.FORBIDDEN_ADDRESS
        assert fetched is HttpError.FORBIDDEN_ADDRESS

    async def test_credentials_do_not_follow_a_redirect_to_another_site(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[httpx.Headers] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers)

            if len(seen) == 1:
                return redirect_to("https://two.example/")

            return httpx.Response(200)

        resolve_to(monkeypatch, {"one.example": [PUBLIC], "two.example": [PUBLIC]})

        await client_over(handler).get(
            "https://one.example/", headers={"Authorization": "Bearer t", "x-a": "b"}
        )

        assert [headers.get("authorization") for headers in seen] == ["Bearer t", None]
        assert [headers.get("x-a") for headers in seen] == ["b", "b"]

    async def test_the_proxy_of_the_environment_is_not_used(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
        monkeypatch.setenv("ALL_PROXY", "http://proxy.example:3128")

        client = http.create(user_agent="test", post_origins=())
        model = llm.create(api_key="k", base_url="https://api.example/v1", model="m")

        assert client._client.trust_env is False
        assert client._client._mounts == {}
        assert isinstance(model, llm.OpenAiCompatibleLlm)
        assert model._client._client.trust_env is False
        assert model._client._client._mounts == {}
        await client.close()
