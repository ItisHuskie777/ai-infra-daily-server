"""The adapters reach a run through the context, so the two
entry points must put the service's own adapters into the context they build."""

import pytest

from app import context
from app import keys
from app import settings
from app.api import app as api_app
from app.sources import registry
from tests.fakes.world import World


async def test_the_default_context_carries_the_adapters_it_is_given() -> None:
    adapters = {"rss": registry.ADAPTERS["rss"]}

    ctx = context.default(adapters)

    assert ctx.adapters is adapters
    await ctx.close()


async def test_the_default_context_carries_the_keys_of_the_settings() -> None:
    ctx = context.default({})

    assert ctx.keys == keys.create_keyrings(
        secret_keys=settings.SECRET_KEYS, email_hmac_keys=settings.EMAIL_HMAC_KEYS
    )

    assert [len(ring) for ring in (ctx.keys.link, ctx.keys.email)] == [2, 2]
    await ctx.close()


async def test_the_api_builds_its_context_with_the_adapters_of_the_service() -> None:
    ctx = api_app._default_context()

    assert ctx.adapters is registry.ADAPTERS
    await ctx.close()


async def test_a_context_of_fakes_carries_the_adapters_of_its_world(
    world: World,
) -> None:
    assert world.ctx.adapters == {"rss": world.adapter}


@pytest.mark.parametrize("kind", sorted(registry.ADAPTERS))
def test_every_adapter_of_the_service_is_listed_under_its_own_kind(kind: str) -> None:
    assert registry.ADAPTERS[kind].kind == kind
