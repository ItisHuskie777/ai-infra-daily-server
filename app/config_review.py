# What a start does not stop for and a release should: values out of the examples of
# this repository, and names that nothing reads.


import difflib
import ipaddress
import re
from ipaddress import IPv4Network
from ipaddress import IPv6Network

from app import settings
from app.settings import Command

# The names and addresses that are set aside for documents (RFC 2606, 5737 and 3849).
_EXAMPLE = re.compile(
    r"\bexample[-_ ]?(?:company|street|town|model)\b"
    r"|\bexample\.(?:com|net|org)\b"
    r"|\.(?:example|invalid|test)\b",
    re.IGNORECASE,
)
_EXAMPLE_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "192.0.2.0/24",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "2001:db8::/32",
    )
)
# Two names this alike differ by a letter or two.
_ALIKE = 0.85
# What begins like this in the environment of a command was meant for it.
_FAMILIES = (
    "CANARY_",
    "DELIVERY_",
    "EDITION_",
    "EMAIL_",
    "LLM_",
    "OIDC_",
    "RESEND_",
    "SIGNUP_",
)


def _is_example(value: object) -> bool:
    match value:
        case IPv4Network() | IPv6Network():
            return any(
                network.version == value.version and network.overlaps(value)
                for network in _EXAMPLE_NETWORKS
            )
        case str():
            return _EXAMPLE.search(value) is not None
        case tuple():
            return any(_is_example(entry) for entry in value)
        case _:
            return False


def examples(command: Command) -> list[str]:
    """Names settings and quotes no value, like `settings.require`."""

    used = (*settings.REQUIRED[command], *settings.OPTIONAL[command])

    return [
        f"{name} still holds an example"
        for name in used
        if _is_example(getattr(settings, name))
    ]


def misspelt() -> list[str]:
    """The variables of this process that look like a setting. One that is like none is
    not reported: a cluster and a shell set many of their own."""

    known = {
        name
        for table in (settings.REQUIRED, settings.OPTIONAL)
        for names in table.values()
        for name in names
    }

    found: list[str] = []

    for name in sorted(settings.ENVIRONMENT_NAMES - known):
        near = difflib.get_close_matches(
            name.upper(), sorted(known), n=1, cutoff=_ALIKE
        )

        if near:
            found.append(f"{name} is not a setting; {near[0]} is")
        elif name.startswith(_FAMILIES):
            found.append(f"{name} is not a setting")

    return found
