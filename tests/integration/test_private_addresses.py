"""S2 at the level of a fetch: the real HTTP client and the real RSS adapter inside
`fetch_all`, over a transport that records every address a connection was opened to.

The unit tests show that `_public_addresses` refuses private addresses. This shows what
the requirement is about: a feed that points or redirects to a private address is
reported as a failed source, nothing is requested from that address, and the other
sources still deliver (FR1.5)."""

import httpx
import pytest

from app.adapters.http import HttpxClient
from app.context import Context
from app.models import RssConfig
from app.models import Source
from app.sources import fetch_all
from app.sources.rss import RssAdapter
from tests.fakes.world import World

pytestmark = [pytest.mark.requirement("S2"), pytest.mark.requirement("FR1.5")]

_PUBLIC = "93.184.216.34"
_OTHER_PUBLIC = "93.184.216.35"
_FEED = (
    '<?xml version="1.0"?><rss version="2.0"><channel><title>Feed</title>'
    "<item><title>A report from the healthy feed</title>"
    "<link>https://news.example.org/a-report</link>"
    "<description>What happened.</description>"
    "<pubDate>Mon, 02 Nov 2026 08:00:00 GMT</pubDate></item></channel></rss>"
)


class Network:
    """Answers per address and keeps the host of every request it was sent."""

    def __init__(self, replies: dict[str, httpx.Response]) -> None:
        self._replies = replies
        self.contacted: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.contacted.append(request.url.host)

        return self._replies.get(request.url.host, httpx.Response(404))


def _context_with_real_http(world: World, network: Network) -> Context:
    return Context(
        http=HttpxClient(
            httpx.AsyncClient(transport=httpx.MockTransport(network.handler))
        ),
        llm=world.llm,
        embeddings=world.embeddings,
        browser=None,
        email=world.email,
        clock=world.clock,
        database=world.database,
        ids=world.ids,
        adapters=world.adapters,
    )


async def _feed_source(world: World, source_id: str, url: str) -> Source:
    source = (await world.add_source(source_id)).model_copy(
        update={"config": RssConfig(url=url)}
    )

    await world.ctx.sources.seed([source], now=world.clock.now())

    return source


async def test_a_feed_that_redirects_to_a_private_address_is_a_failed_source(
    world: World,
) -> None:
    network = Network(
        {
            _PUBLIC: httpx.Response(302, headers={"location": "http://10.0.0.1/feed"}),
            _OTHER_PUBLIC: httpx.Response(200, text=_FEED),
        }
    )

    ctx = _context_with_real_http(world, network)

    sources = [
        await _feed_source(world, "redirecting", f"http://{_PUBLIC}/feed"),
        await _feed_source(world, "healthy", f"http://{_OTHER_PUBLIC}/feed"),
    ]

    outcome = await fetch_all.fetch_all(ctx, sources, adapters={"rss": RssAdapter()})

    assert "10.0.0.1" not in network.contacted

    assert {health.source_id: health.ok for health in outcome.health} == {
        "redirecting": False,
        "healthy": True,
    }

    assert [item.title for item in outcome.items] == ["A report from the healthy feed"]


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "[::1]", "[fe80::1]"],
)
async def test_a_feed_at_a_private_address_is_never_requested(
    world: World, address: str
) -> None:
    network = Network({})
    ctx = _context_with_real_http(world, network)
    sources = [await _feed_source(world, "inside", f"http://{address}/feed")]

    outcome = await fetch_all.fetch_all(ctx, sources, adapters={"rss": RssAdapter()})

    assert network.contacted == []
    assert [health.ok for health in outcome.health] == [False]
    assert outcome.items == ()
