from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta

from app import failover
from app import keys
from app import settings
from app.repositories.operator_status import OperatorStatusRepository
from app.repositories.operator_status import QueueCount
from app.repositories.operator_status import RunLine
from app.repositories.users import User
from app.web import readiness
from app.web.context import WebContext


def _at(moment: datetime | str | None) -> str:
    if isinstance(moment, str):
        return f"{moment} (cannot be read)"

    return "-" if moment is None else f"{moment:%Y-%m-%d %H:%M:%S}Z"


def _print(title: str, rows: Sequence[str]) -> None:
    print(f"\n{title}")

    for row in rows or ("none",):
        print(f"  {row}")


def _run(run: RunLine) -> str:
    ended = "running or lost" if run.outcome is None else run.outcome

    return f"{_at(run.started_at)}  to {_at(run.finished_at)}  {ended} ({run.stage})"


def _queue(queue: QueueCount) -> str:
    return f"{queue.state}: {queue.count}, the oldest from {_at(queue.oldest_at)}"


async def _server(ctx: WebContext) -> list[str]:
    state = await ctx.database.server_state()
    confirms = await ctx.database.confirms_commits()
    version = await ctx.schema_version.current()
    is_known = readiness.SCHEMA_MIN <= version <= readiness.SCHEMA_MAX

    match settings.DATABASE_REPLICATION:
        case "synchronous" if failover.loses_commits(state):
            replication = "NOT SYNCHRONOUS: a failover would lose commits"
        case "synchronous":
            replication = "synchronous"
        case _:
            replication = (
                f"not checked (DATABASE_REPLICATION={settings.DATABASE_REPLICATION})"
            )

    return [
        f"schema: {version}{'' if is_known else ' (NOT KNOWN to this release)'}",
        f"server: {'writable' if state.is_writable else 'READ-ONLY'}",
        f"replication: {replication}",
        f"commits: {'confirmed' if confirms else 'NOT CONFIRMED, writes hang'}",
    ]


async def show(ctx: WebContext) -> None:
    """The state of the service on one page. It names no reader and is not audited."""

    status = OperatorStatusRepository(ctx.database)
    now = await ctx.database.now()
    print(f"Status at {_at(now)}")
    _print("Database", await _server(ctx))

    _print(
        "Flags",
        [
            f"{state.flag}: {'SET' if state.is_set else 'clear'}"
            + (
                ""
                if state.updated_at is None
                else f", by {state.updated_by} at {_at(state.updated_at)}"
            )
            for state in await ctx.system_flags.list_all()
        ],
    )

    _print(
        "Newest editions",
        [
            f"{edition.id}  {edition.state}, {edition.entry_count} entries, created "
            f"{_at(edition.created_at)}, released {_at(edition.released_at)}"
            for edition in await status.editions()
        ],
    )

    _print("Content runs", [_run(run) for run in await status.runs("content")])
    _print("Maintenance runs", [_run(run) for run in await status.runs("maintain")])
    # A date of the reader: in the east it is a day ahead of UTC.
    yesterday = (now - timedelta(days=1)).date().isoformat()

    _print(
        "Digests since yesterday",
        [
            f"{entry.local_date}  {entry.state}: {entry.count}"
            + ("" if entry.error is None else f" ({entry.error})")
            for entry in await status.deliveries_since(yesterday)
        ],
    )

    _print("Open batches", [_queue(entry) for entry in await status.open_batches()])
    _print("Waiting login mail", [_queue(entry) for entry in await status.open_mail()])

    _print(
        "Failing sources",
        [
            f"{source.id}: {source.error or 'no reason'}, at {_at(source.failed_at)}"
            for source in await status.failing_sources()
        ],
    )


async def _address(ctx: WebContext, user: User) -> str:
    if user.email is None or len(ctx.keys.email) == 0:
        return "not looked up, EMAIL_HMAC_KEYS is not set"

    macs = keys.macs(ctx.keys.email, user.email)

    if await ctx.suppressions.is_suppressed(macs):
        return "suppressed after bounces or a complaint; `user unsuppress` lifts it"

    return "may get mail"


async def show_reader(ctx: WebContext, user: User) -> None:
    """Without the address: the output often ends up in a ticket."""

    status = OperatorStatusRepository(ctx.database)
    print(f"Reader {user.id}: {user.status}")

    print(
        f"  digest at {user.delivery_hour:02}:00 {user.timezone}, "
        f"canary: {'on' if user.canary else 'off'}"
    )

    print(f"  address: {await _address(ctx, user)}")

    _print(
        "Newest digests",
        [
            f"{entry.local_date}  {entry.state}"
            + ("" if entry.error is None else f" ({entry.error})")
            + f", due {_at(entry.due_at)}, ended {_at(entry.finished_at)}, attempts "
            f"{entry.attempts}, batch {entry.batch_id or '-'} "
            f"{entry.batch_state or ''}".rstrip()
            for entry in await status.reader_deliveries(user.id)
        ],
    )

    _print(
        "Newest events of the mail provider",
        [
            f"{_at(event.created_at)}  {event.type}"
            for event in await status.reader_events(user.id)
        ],
    )
