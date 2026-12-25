import ipaddress
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from app.web.client_address import AddressLimiter
from app.web.client_address import client_address

_NOW = datetime(2026, 12, 25, 8, 5, tzinfo=UTC)
_TRUSTED = (ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("192.0.2.1/32"))


class TestClientAddress:
    @pytest.mark.parametrize(
        ("peer", "forwarded", "expected"),
        [
            # Nobody vouches for the header of a stranger.
            ("203.0.113.7", ["198.51.100.1"], "203.0.113.7"),
            ("10.0.0.1", [], "10.0.0.1"),
            ("10.0.0.1", ["203.0.113.7"], "203.0.113.7"),
            # What the client wrote is left of what the proxies added.
            ("10.0.0.1", ["1.2.3.4, 203.0.113.7, 192.0.2.1"], "203.0.113.7"),
            ("10.0.0.1", ["1.2.3.4", "203.0.113.7, 10.9.9.9"], "203.0.113.7"),
            ("10.0.0.1", ["203.0.113.7, unknown"], "10.0.0.1"),
            ("10.0.0.1", ["10.0.0.3, 10.0.0.2"], "10.0.0.3"),
            ("::ffff:10.0.0.1", ["2001:db8::1"], "2001:db8::1"),
            ("", ["203.0.113.7"], ""),
        ],
    )
    def test_it_is_the_rightmost_hop_that_is_not_a_proxy_of_ours(
        self, peer: str, forwarded: list[str], expected: str
    ) -> None:
        assert client_address(peer, forwarded, trusted=_TRUSTED) == expected

    def test_without_trusted_proxies_the_header_is_never_believed(self) -> None:
        assert client_address("10.0.0.1", ["203.0.113.7"], trusted=()) == "10.0.0.1"


class TestAddressLimiter:
    def test_it_counts_each_address_within_the_hour(self) -> None:
        limiter = AddressLimiter()

        admitted = [limiter.admits("203.0.113.7", limit=2, now=_NOW) for _ in range(3)]

        assert admitted == [True, True, False]
        assert limiter.admits("203.0.113.8", limit=2, now=_NOW)
        assert limiter.admits("203.0.113.7", limit=2, now=_NOW + timedelta(hours=1))

    def test_the_addresses_of_one_ipv6_network_are_one_client(self) -> None:
        limiter = AddressLimiter()
        first = limiter.admits("2001:db8:0:1::1", limit=1, now=_NOW)

        assert first
        assert not limiter.admits("2001:db8:0:1:ffff::2", limit=1, now=_NOW)
        assert limiter.admits("2001:db8:0:2::1", limit=1, now=_NOW)

    def test_its_memory_is_bounded_and_the_oldest_address_goes(self) -> None:
        limiter = AddressLimiter(capacity=2)

        for last in (1, 2, 1, 3):
            limiter.admits(f"203.0.113.{last}", limit=2, now=_NOW)

        assert len(limiter) == 2
        assert not limiter.admits("203.0.113.1", limit=2, now=_NOW)
