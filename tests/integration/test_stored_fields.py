"""What a stored item gives back, field by field.

Written after mutation analysis of `repositories/items.py`: two mutants in
`to_stored_item` survived, one that dropped the comments of an item and one that turned
a missing author into the text "None". No test had read an item with comments, or one
without an author, back from the database."""

from app.models import Comment
from app.models import Engagement
from tests.fakes.adapters import make_item
from tests.fakes.world import World


async def test_comments_and_engagement_come_back_as_they_were_stored(
    world: World,
) -> None:
    item = make_item("alpha", "discussed", published_at=world.clock.now()).model_copy(
        update={
            "comments": (
                Comment(id="c1", author="ann", text="First comment.", score=12),
                Comment(
                    id="c2",
                    author=None,
                    text="Second comment.",
                    url="https://x.example.org/c2",
                ),
            ),
            "engagement": Engagement(likes=3, comments=2),
            "tags": ("models", "release"),
        }
    )

    await world.ctx.items.insert_new([item], first_seen_at=world.clock.now())

    stored = (await world.ctx.items.find_by_ids([item.id]))[0]

    assert stored.comments == item.comments
    assert stored.engagement == item.engagement
    assert stored.tags == item.tags


async def test_an_item_without_an_author_has_no_author_when_read_back(
    world: World,
) -> None:
    item = make_item("alpha", "anonymous", published_at=world.clock.now())
    await world.ctx.items.insert_new([item], first_seen_at=world.clock.now())

    stored = (await world.ctx.items.find_by_ids([item.id]))[0]

    assert item.author is None
    assert stored.author is None


async def test_an_author_comes_back_as_written(world: World) -> None:
    item = make_item(
        "alpha", "signed", published_at=world.clock.now(), author="Ann Example"
    )

    await world.ctx.items.insert_new([item], first_seen_at=world.clock.now())

    stored = (await world.ctx.items.find_by_ids([item.id]))[0]

    assert stored.author == "Ann Example"
