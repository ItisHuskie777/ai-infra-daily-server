"""Observation helpers for the system tests: they read what a run left in the
database, which is the state the requirements are stated over."""

from app.models import Digest
from app.repositories import RunRecord
from tests.fakes.world import World
from tests.instrumentation.secret_watch import no_secret_leaves


async def lease_holders(world: World) -> list[str]:
    rows = await world.database.fetch_all("SELECT holder FROM run_lease")

    return [str(row["holder"]) for row in rows]


async def runs(world: World) -> list[RunRecord]:
    """Oldest first."""

    return list(reversed(await world.ctx.runs.list_recent(limit=1000)))


async def digests(world: World) -> list[Digest]:
    """Oldest first."""

    return list(reversed(await world.ctx.digests.list_recent(limit=1000)))


async def sent_items(world: World) -> list[tuple[str, str]]:
    """One `(digest id, item id)` pair for every item of every digest that was sent."""

    rows = await world.database.fetch_all(
        "SELECT d.id AS digest_id, listed.value AS item_id FROM digest_events de "
        "JOIN digests d ON d.id = de.digest_id, json_each(de.item_ids_json) AS listed "
        "WHERE d.delivery_status = 'sent' ORDER BY d.created_at"
    )

    return [(str(row["digest_id"]), str(row["item_id"])) for row in rows]


async def unfinished_runs(world: World) -> int:
    rows = await world.database.fetch_all(
        "SELECT id FROM runs WHERE finished_at IS NULL"
    )

    return len(rows)


__all__ = ["no_secret_leaves"]
