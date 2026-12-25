import ipaddress
from collections import OrderedDict
from collections.abc import Sequence
from datetime import datetime
from ipaddress import IPv4Address
from ipaddress import IPv6Address

from app.settings import Network

_IPV6_PREFIX = 64
_WINDOW_SECONDS = 3_600


def _parsed(text: str) -> IPv4Address | IPv6Address | None:
    try:
        address = ipaddress.ip_address(text.strip())
    except ValueError:
        # NOTE: The ipaddress module has no parser that does not raise.
        return None

    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped

    return address


def client_address(
    peer: str, forwarded: Sequence[str], *, trusted: Sequence[Network]
) -> str:
    """The rightmost hop that is not a proxy of ours. Everything left of it was written
    by that hop, which can write what it likes. `forwarded` holds the values of every
    `X-Forwarded-For` header, in order."""

    found = _parsed(peer)

    if found is None:
        return peer

    hops = [hop for value in forwarded for hop in value.split(",")]

    while hops and any(found in network for network in trusted):
        hop = _parsed(hops.pop())

        if hop is None:
            break

        found = hop

    return str(found)


def network_of(address: str) -> str:
    """One IPv6 customer has at least a /64 and could use a new address each time."""

    parsed = _parsed(address)

    if isinstance(parsed, IPv6Address):
        return str(ipaddress.ip_network((parsed, _IPV6_PREFIX), strict=False))

    return address


class AddressLimiter:
    """Counts the requests of each client address in this hour and in this process. It
    remembers a bounded number of addresses and forgets the one seen longest ago."""

    __slots__ = ("_capacity", "_counts")

    def __init__(self, *, capacity: int = 50_000) -> None:
        self._capacity = capacity
        self._counts: OrderedDict[str, tuple[int, int]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._counts)

    def admits(self, address: str, *, limit: int, now: datetime) -> bool:
        window = int(now.timestamp()) // _WINDOW_SECONDS
        bucket = network_of(address)
        counted_in, count = self._counts.pop(bucket, (window, 0))
        count = count + 1 if counted_in == window else 1
        self._counts[bucket] = (window, count)

        if len(self._counts) > self._capacity:
            self._counts.popitem(last=False)

        return count <= limit
