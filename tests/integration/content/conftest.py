from collections.abc import AsyncGenerator

import pytest

from tests.fakes.content_world import FULL_EDITION
from tests.fakes.content_world import ContentWorld
from tests.fakes.stores import OpenDatabase


@pytest.fixture
async def content(open_store: OpenDatabase) -> AsyncGenerator[ContentWorld]:
    """A content process whose only source has enough stories for an edition."""

    world = ContentWorld(open_store)
    await world.prepare()
    world.publish_items(FULL_EDITION)

    yield world

    await world.close()
