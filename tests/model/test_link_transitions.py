"""Tests derived from model M4, one signed link from the email.

Each walk follows a real link of a digest that was built and sent by the pipeline,
through the HTTP routes of the API. Both kinds of link are walked: a quiz answer, which
changes the profile, and a feedback link, which changes a source weight. A step that
stays in its state must leave the feedback, quiz, preference, source and thread tables
exactly as they were."""

from collections.abc import AsyncGenerator

import httpx
import pytest

from app.models import DigestStyle
from tests.fakes.api import api_client
from tests.fakes.world import World
from tests.model.drivers import LinkDriver
from tests.model.walking import follow
from tests.models import link
from tests.models import walks
from tests.models.walks import Walk

pytestmark = [
    pytest.mark.requirement("FR7.2"),
    pytest.mark.requirement("FR7.2b"),
    pytest.mark.model("link"),
]

_KINDS = ("quiz", "feedback")


@pytest.fixture
async def client(world: World) -> AsyncGenerator[httpx.AsyncClient]:
    async with api_client(world) as connected:
        yield connected


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize(
    "walk", walks.transition_walks(link.MODEL), ids=lambda walk: walk.label
)
async def test_transition(
    world: World, client: httpx.AsyncClient, kind: str, walk: Walk
) -> None:
    driver = LinkDriver(world, client, kind)
    await driver.prepare()

    await follow(driver, walk)


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize(
    "walk", walks.transition_pairs(link.MODEL), ids=lambda walk: walk.label
)
async def test_transition_pair(
    world: World, client: httpx.AsyncClient, kind: str, walk: Walk
) -> None:
    driver = LinkDriver(world, client, kind)
    await driver.prepare()

    await follow(driver, walk)


class TestALinkActsOnce:
    async def test_two_posts_of_a_quiz_link_move_the_style_one_rung(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        driver = LinkDriver(world, client, "quiz")
        await driver.prepare()

        first = await driver.apply(link.POST_VALID)
        second = await driver.apply(link.POST_VALID)

        profile = await world.ctx.preferences.profile()
        assert (first, second) == (link.PAGE_DONE, link.PAGE_ALREADY)
        assert profile.digest_style is DigestStyle.DEEP

    async def test_two_posts_of_a_feedback_link_raise_the_weight_once(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        driver = LinkDriver(world, client, "feedback")
        await driver.prepare()

        await driver.apply(link.POST_VALID)
        await driver.apply(link.POST_VALID)

        alpha = await world.ctx.sources.find_by_id("alpha")
        assert getattr(alpha, "weight", None) == pytest.approx(1.1)
