import argparse
import asyncio
import json
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Mapping
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import assert_never

from app import keys
from app import logging
from app import metrics
from app.adapters import http
from app.commands import _common
from app.commands import _status
from app.models import BlueskyConfig
from app.models import Language
from app.models import RssConfig
from app.models import Source
from app.models import SourceCategory
from app.models import XConfig
from app.models import XiaohongshuConfig
from app.repositories.edition_rules import EditionRulesRepository
from app.repositories.suppressions import SuppressionReason
from app.repositories.system_flags import SystemFlag
from app.repositories.users import User
from app.repositories.users import UserStatus
from app.result import OnSuccess
from app.result import is_error
from app.web import account
from app.web import context
from app.web import lifting
from app.web.context import WebContext

type _Actions = argparse._SubParsersAction[argparse.ArgumentParser]
type _Handler = Callable[[WebContext, argparse.Namespace], Awaitable[int]]

logger = logging.get_logger(__name__)

_MINUTE = timedelta(minutes=1)
# As CANARY_HOLD_MINUTES.
_MAX_HOLD_MINUTES = 1_440


def _actor(text: str) -> str:
    """The name goes into the audit log, one line per entry."""

    if text.strip() == "" or not text.isprintable():
        # NOTE: argparse asks a type function to reject a value by this exception.
        raise argparse.ArgumentTypeError("must be a name")

    return text.strip()


def _add(actions: _Actions, name: str, text: str) -> argparse.ArgumentParser:
    """Every command that changes something or names a reader goes through here, so none
    can leave out who ran it."""

    parser = actions.add_parser(name, help=text)

    parser.add_argument(
        "--actor", required=True, type=_actor, help="who does this, for the audit log"
    )

    return parser


def _group(areas: _Actions, name: str, text: str) -> _Actions:
    return areas.add_parser(name, help=text).add_subparsers(
        dest="action", required=True
    )


def _configure_editions(areas: _Actions) -> None:
    editions = _group(areas, "edition", "hold, release or revoke an edition")

    for action, text in (
        ("hold", "stop using a published edition"),
        ("release", "use a held edition again"),
        ("revoke", "stop using an edition for good"),
    ):
        _add(editions, action, text).add_argument("edition")

    every = _group(areas, "editions", "set what holds for every edition")

    min_hold = _add(
        every, "min-hold", "how long readers wait for a new edition at the least"
    )

    min_hold.add_argument("--minutes", required=True, type=int)
    events = _group(areas, "event", "take one event out of every edition")

    for action, text in (
        ("unpublish", "leave the event out of every digest from now on"),
        ("republish", "undo that"),
    ):
        _add(events, action, text).add_argument("event")


def _configure_users(areas: _Actions) -> None:
    user = _group(areas, "user", "act on one user")
    _add(user, "status", "print the last digests of the user").add_argument("email")
    _add(user, "suspend", "stop every digest to the user").add_argument("email")
    _add(user, "unsuspend", "let the user sign in again").add_argument("email")
    _add(user, "unsuppress", "send mail to the address again").add_argument("email")

    _add(
        user, "unlink", "let the next login with the address have the account"
    ).add_argument("email")

    canary = _add(user, "canary", "give the user each edition first")
    canary.add_argument("email")
    canary.add_argument("--off", action="store_true", help="take the user out again")
    _add(user, "delete", "delete the account").add_argument("email")
    _add(user, "export", "print what is stored about the user").add_argument("email")
    users = _group(areas, "users", "act on many users")
    deprovision = _add(users, "deprovision", "delete the accounts of a list")

    deprovision.add_argument(
        "--file", required=True, type=Path, help="one address or user id per line"
    )

    deleted = _add(
        users, "deleted", "print the ids of the accounts deleted since a day"
    )

    deleted.add_argument(
        "--since", required=True, type=date.fromisoformat, metavar="YYYY-MM-DD"
    )


def _instant(text: str) -> datetime:
    """A time without a zone is UTC, as in the logs."""

    moment = datetime.fromisoformat(text)

    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _configure_repairs(areas: _Actions) -> None:
    digests = _group(areas, "digests", "act on the digests of a day")

    requeue = _add(
        digests,
        "requeue",
        "send the failed digests of a day again, if in time",
    )

    requeue.add_argument(
        "--date", required=True, type=date.fromisoformat, metavar="YYYY-MM-DD"
    )

    suppressions = _group(areas, "suppressions", "act on many suppressed addresses")

    lift = _add(
        suppressions,
        "lift",
        "undo the suppressions that a fault made in a period",
    )

    # Not a complaint: that is the word of a reader, and `user unsuppress` undoes one.
    lift.add_argument(
        "--reason",
        required=True,
        choices=[
            reason.value
            for reason in SuppressionReason
            if reason is not SuppressionReason.COMPLAINT
        ],
    )

    for name in ("--since", "--until"):
        lift.add_argument(name, required=True, type=_instant, metavar="TIME")


def _configure_sources(areas: _Actions) -> None:
    sources = _group(areas, "source", "add or switch a source")
    add = _add(sources, "add", "add a source, switched off")
    add.add_argument("id")
    add.add_argument("--name", required=True)

    add.add_argument(
        "--category", required=True, choices=[entry.value for entry in SourceCategory]
    )

    add.add_argument(
        "--language", required=True, choices=[entry.value for entry in Language]
    )

    add.add_argument(
        "--config",
        required=True,
        help='JSON, such as {"kind": "rss", "url": "https://example.org/feed"}',
    )

    add.add_argument("--terms-reference", help="where the terms of use were checked")
    _add(sources, "enable", "fetch the source").add_argument("id")
    _add(sources, "disable", "stop fetching the source").add_argument("id")

    _add(
        sources, "retry", "read a source again that rests after it broke its limits"
    ).add_argument("id")


def configure(parser: argparse.ArgumentParser) -> None:
    areas = parser.add_subparsers(dest="area", required=True)
    areas.add_parser("status", help="print the state of the service; changes nothing")

    for name, text in (
        ("pause", "set a system flag"),
        ("resume", "clear a system flag"),
    ):
        _add(areas, name, text).add_argument("flag", choices=metrics.FLAGS)

    _configure_editions(areas)
    _configure_users(areas)
    _configure_repairs(areas)
    _configure_sources(areas)


def _failed(text: str) -> int:
    print(text)

    return _common.FAILED


def _done(text: str) -> int:
    print(text)

    return _common.OK


async def _show_status(ctx: WebContext, _: argparse.Namespace) -> int:
    await _status.show(ctx)

    return _common.OK


async def _change_flag(ctx: WebContext, args: argparse.Namespace) -> int:
    flag = SystemFlag(args.flag)
    is_set = args.area == "pause"

    async with ctx.database.atomic():
        await ctx.system_flags.change(flag, is_set=is_set, actor=args.actor)

        await ctx.audit_log.add(
            ctx.ids.new(), actor=args.actor, action=f"flag.{args.area}", target=flag
        )

    return _done(f"{flag} is {'set' if is_set else 'clear'}")


async def _apply_to_edition(
    ctx: WebContext, args: argparse.Namespace
) -> OnSuccess[None]:
    control = ctx.edition_control

    match args.action:
        case "hold":
            return await control.hold(args.edition)
        case "release":
            return await control.release(args.edition)
        case "revoke":
            return await control.revoke(args.edition)
        case _:
            assert_never(args.action)


async def _change_edition(ctx: WebContext, args: argparse.Namespace) -> int:
    async with ctx.database.atomic():
        changed = await _apply_to_edition(ctx, args)

        if not is_error(changed):
            await ctx.audit_log.add(
                ctx.ids.new(),
                actor=args.actor,
                action=f"{args.area}.{args.action}",
                target=args.edition,
            )

    if is_error(changed):
        return _failed(f"edition {args.edition}: {changed}")

    return _done(f"edition {args.edition}: {args.action} done")


async def _change_rules(ctx: WebContext, args: argparse.Namespace) -> int:
    if not 0 <= args.minutes <= _MAX_HOLD_MINUTES:
        return _failed(f"--minutes must be from 0 to {_MAX_HOLD_MINUTES}")

    rules = EditionRulesRepository(ctx.database)
    wanted = timedelta(minutes=args.minutes)

    async with ctx.database.atomic():
        before = await rules.min_hold()
        await rules.set_min_hold(wanted)

        await ctx.audit_log.add(
            ctx.ids.new(),
            actor=args.actor,
            action="editions.min-hold",
            detail={"minutes": args.minutes, "before": before // _MINUTE},
        )

    return _done(
        f"editions published from now on wait {args.minutes} minutes or longer; "
        "set CANARY_HOLD_MINUTES of the content run to the same"
    )


async def _change_event(ctx: WebContext, args: argparse.Namespace) -> int:
    control = ctx.edition_control

    async with ctx.database.atomic():
        changed = await (
            control.unpublish_event(args.event)
            if args.action == "unpublish"
            else control.republish_event(args.event)
        )

        if not is_error(changed):
            await ctx.audit_log.add(
                ctx.ids.new(),
                actor=args.actor,
                action=f"event.{args.action}",
                target=args.event,
                detail={"events": list(changed)},
            )

    if is_error(changed):
        return _failed(f"event {args.event}: {changed}")

    done = f"{args.action} done for: {', '.join(changed)}"

    if args.action == "unpublish":
        return _done(done)

    kept_out = await control.still_withdrawn(args.event)

    if len(kept_out) == 0:
        return _done(done)

    return _done(
        f"{done}; the story stays out until these are republished too: "
        f"{', '.join(kept_out)}"
    )


async def _find(ctx: WebContext, name: str) -> User | None:
    """By address or, without an "@", by id."""

    if "@" not in name:
        return await ctx.users.find_by_id(name)

    address = keys.normalise_email(name)

    return None if is_error(address) else await ctx.users.find_by_email(address)


async def _suspend(ctx: WebContext, user: User, actor: str) -> int:
    async with ctx.database.atomic():
        changed = await ctx.users.change_status(
            user.id,
            UserStatus.SUSPENDED,
            only_from=(
                UserStatus.PENDING,
                UserStatus.ACTIVE,
                UserStatus.UNSUBSCRIBED,
            ),
        )

        await ctx.deliveries.cancel_open(user.id)
        await ctx.sessions.delete_all_of(user.id)

        if changed:
            await ctx.audit_log.add(
                ctx.ids.new(), actor=actor, action="user.suspend", target=user.id
            )

    if not changed and user.status is not UserStatus.SUSPENDED:
        return _failed(f"user {user.id} was not suspended: the account is deleted")

    return _done(f"user {user.id} is suspended")


async def _unsuspend(ctx: WebContext, user: User, actor: str) -> int:
    async with ctx.database.atomic():
        # NOTE: Not active. An unsubscription or a bounce during the suspension changed
        # nothing, and a sign-in starts no mail: the user signs up again and agrees to
        # it on the page that the link opens.
        changed = await ctx.users.change_status(
            user.id, UserStatus.UNSUBSCRIBED, only_from=(UserStatus.SUSPENDED,)
        )

        if changed:
            await ctx.audit_log.add(
                ctx.ids.new(), actor=actor, action="user.unsuspend", target=user.id
            )

    if not changed:
        return _failed(f"user {user.id} is not suspended")

    return _done(
        f"user {user.id} may sign in; the digests start when they sign up again"
    )


def _what_is_next(user: User | None) -> str:
    """The suppression is one thing and the subscription another: a hard bounce and a
    complaint end both, and only the reader can start the second again."""

    if user is None:
        return "it has no account, so digests start when the reader signs up"

    match user.status:
        case UserStatus.ACTIVE:
            return f"user {user.id} is still subscribed and gets the next digest"
        case UserStatus.UNSUBSCRIBED:
            return (
                f"user {user.id} stays unsubscribed and gets no digest until they sign "
                "up again and confirm"
            )
        case UserStatus.PENDING:
            return (
                f"user {user.id} has not confirmed; digests start when they sign up "
                "again and open the link"
            )
        case UserStatus.SUSPENDED:
            return (
                f"user {user.id} is suspended and gets nothing; "
                "`aid admin user unsuspend` ends that"
            )
        case UserStatus.DELETED:
            return f"the account of user {user.id} is deleted"
        case _:
            assert_never(user.status)


async def _unsuppress(ctx: WebContext, args: argparse.Namespace) -> int:
    """By address and not by user: the suppression outlives the account."""

    address = keys.normalise_email(args.email)

    if is_error(address):
        return _failed("not an address")

    if len(ctx.keys.email) == 0:
        return _failed("EMAIL_HMAC_KEYS is needed to find the suppression")

    async with ctx.database.atomic():
        user = await ctx.users.find_by_email(address)
        removed = await ctx.suppressions.remove(keys.macs(ctx.keys.email, address))

        if removed:
            await ctx.audit_log.add(
                ctx.ids.new(),
                actor=args.actor,
                action="user.unsuppress",
                target=None if user is None else user.id,
            )

    if not removed:
        return _failed("the address is not suppressed")

    print(f"the address may get mail again; {_what_is_next(user)}")

    # Temporary bounces leave the subscription, and the provider goes on sending.
    if user is None or user.status is not UserStatus.ACTIVE:
        print("the provider has a list of its own: remove the address there too")

    return _common.OK


async def _unlink(ctx: WebContext, user: User, actor: str) -> int:
    """For a person who has a new account at the identity provider."""

    async with ctx.database.atomic():
        await ctx.users.lock(user.id)
        is_linked = await ctx.identities.delete_of(user.id)

        if is_linked:
            await ctx.sessions.delete_all_of(user.id)

            await ctx.audit_log.add(
                ctx.ids.new(), actor=actor, action="user.unlink", target=user.id
            )

    if not is_linked:
        return _failed(f"user {user.id} is not linked to an identity")

    return _done(f"user {user.id} goes to whoever logs in with the address next")


async def _set_canary(ctx: WebContext, user: User, actor: str, *, canary: bool) -> int:
    async with ctx.database.atomic():
        await ctx.users.set_canary(user.id, canary=canary)

        await ctx.audit_log.add(
            ctx.ids.new(),
            actor=actor,
            action="user.canary",
            target=user.id,
            detail={"canary": canary},
        )

    return _done(f"user {user.id} canary: {'on' if canary else 'off'}")


async def _show_reader(ctx: WebContext, user: User, actor: str) -> int:
    await ctx.audit_log.add(
        ctx.ids.new(), actor=actor, action="user.status", target=user.id
    )

    await _status.show_reader(ctx, user)

    return _common.OK


async def _export(ctx: WebContext, user: User, actor: str) -> int:
    await ctx.audit_log.add(
        ctx.ids.new(), actor=actor, action="user.export", target=user.id
    )

    exported = await account.export(ctx, user)

    return _done(json.dumps(exported, indent=2, ensure_ascii=False))


async def _change_user(ctx: WebContext, args: argparse.Namespace) -> int:
    if args.action == "unsuppress":
        return await _unsuppress(ctx, args)

    user = await _find(ctx, args.email)

    if user is None:
        return _failed("no such user")

    # Only by its id: a deleted account has no address.
    if user.status is UserStatus.DELETED:
        return _failed(f"the account of user {user.id} is deleted")

    if args.action == "unlink":
        return await _unlink(ctx, user, args.actor)

    return await _change_found(ctx, user, args)


async def _change_found(ctx: WebContext, user: User, args: argparse.Namespace) -> int:
    match args.action:
        case "status":
            return await _show_reader(ctx, user, args.actor)
        case "suspend":
            return await _suspend(ctx, user, args.actor)
        case "unsuspend":
            return await _unsuspend(ctx, user, args.actor)
        case "canary":
            return await _set_canary(ctx, user, args.actor, canary=not args.off)
        case "export":
            return await _export(ctx, user, args.actor)
        case "delete":
            await account.delete(ctx, user.id, actor=args.actor)

            return _done(f"user {user.id} is deleted")
        case _:
            assert_never(args.action)


async def _deprovision(ctx: WebContext, args: argparse.Namespace) -> int:
    path: Path = args.file

    if not await asyncio.to_thread(path.is_file):
        return _failed("no such file")

    text = await asyncio.to_thread(path.read_text, encoding="utf-8-sig")

    entries = [
        (number, line.strip())
        for number, line in enumerate(text.splitlines(), start=1)
        if line.strip() != ""
    ]

    deleted = 0
    unknown: list[str] = []

    for number, name in entries:
        user = await _find(ctx, name)

        if user is None:
            unknown.append(str(number))
        elif await account.delete(ctx, user.id, actor=args.actor):
            deleted += 1

    print(f"deleted {deleted} of {len(entries)} account(s)")

    # NOTE: Lines and not addresses, since this is often the output of a job.
    if unknown:
        print(f"no account for line(s): {', '.join(unknown)}")

    return _common.OK


async def _list_deleted(ctx: WebContext, args: argparse.Namespace) -> int:
    """For a restore: the ids go into a file that `users deprovision` reads. The audit
    log is in the database, so the list has to be taken before the restore."""

    since = datetime.combine(args.since, datetime.min.time(), tzinfo=UTC)

    for user_id in await ctx.audit_log.targets_since(account.DELETED, since):
        print(user_id)

    return _common.OK


async def _change_users(ctx: WebContext, args: argparse.Namespace) -> int:
    match args.action:
        case "deleted":
            return await _list_deleted(ctx, args)
        case "deprovision":
            return await _deprovision(ctx, args)
        case _:
            assert_never(args.action)


async def _requeue(ctx: WebContext, args: argparse.Namespace) -> int:
    day = args.date.isoformat()

    async with ctx.database.atomic():
        count = await ctx.deliveries.requeue_failed(day)

        await ctx.audit_log.add(
            ctx.ids.new(),
            actor=args.actor,
            action="digests.requeue",
            target=day,
            detail={"count": count},
        )

    return _done(f"{count} failed digest(s) of {day} wait to be sent again")


async def _lift(ctx: WebContext, args: argparse.Namespace) -> int:
    if len(ctx.keys.email) == 0:
        return _failed("EMAIL_HMAC_KEYS is needed to find the readers")

    lifted = await lifting.lift_suppressions(
        ctx,
        SuppressionReason(args.reason),
        since=args.since,
        until=args.until,
        actor=args.actor,
    )

    if is_error(lifted):
        return _failed("a complaint is the word of a reader and is not lifted here")

    return _done(
        f"{lifted.addresses} address(es) may get mail again, and {lifted.readers} "
        "reader(s) are subscribed again; the provider has a list of its own"
    )


def _source(args: argparse.Namespace) -> Source | None:
    try:
        return Source.model_validate(
            {
                "id": args.id,
                "name": args.name,
                "category": args.category,
                "language": args.language,
                "enabled": False,
                "weight": 1.0,
                "config": json.loads(args.config),
                "terms_reference": args.terms_reference,
            }
        )
    except ValueError:
        # NOTE: Both parsers raise; their errors are kinds of ValueError.
        return None


async def _source_problem(source: Source) -> str | None:
    match source.config:
        case XConfig(mode="home") | XiaohongshuConfig(mode="following"):
            return "the timeline of a personal account cannot be a source"
        case RssConfig(url=url) if not await http.is_public_url(url):
            return "the address is not a web address on the public internet"
        case BlueskyConfig(feed_uri=str(uri)) if not uri.startswith("at://"):
            return "a feed of Bluesky has an at:// address"
        case _:
            return None


async def _add_source(ctx: WebContext, args: argparse.Namespace) -> int:
    source = _source(args)

    if source is None:
        return _failed("the source or its configuration is not valid")

    problem = await _source_problem(source)

    if problem is not None:
        return _failed(problem)

    async with ctx.database.atomic():
        added = await ctx.sources.add(source)

        if added:
            await ctx.audit_log.add(
                ctx.ids.new(), actor=args.actor, action="source.add", target=source.id
            )

    if not added:
        return _failed(f"source {source.id} exists already")

    return _done(f"source {source.id} added, switched off")


async def _switch_source(ctx: WebContext, args: argparse.Namespace) -> int:
    async with ctx.database.atomic():
        changed = await ctx.sources.set_enabled(
            args.id, enabled=args.action == "enable", now=ctx.clock.now()
        )

        if not is_error(changed):
            await ctx.audit_log.add(
                ctx.ids.new(),
                actor=args.actor,
                action=f"source.{args.action}",
                target=args.id,
            )

    if is_error(changed):
        return _failed(f"source {args.id}: {changed}")

    return _done(f"source {args.id}: {args.action} done")


async def _retry_source(ctx: WebContext, args: argparse.Namespace) -> int:
    source = await ctx.sources.find_by_id(args.id)

    if is_error(source):
        return _failed(f"source {args.id}: {source}")

    if not source.enabled:
        return _failed(f"source {args.id} is switched off; `source enable` reads it")

    async with ctx.database.atomic():
        await ctx.sources.forgive([args.id], now=ctx.clock.now())

        await ctx.audit_log.add(
            ctx.ids.new(), actor=args.actor, action="source.retry", target=args.id
        )

    return _done(f"source {args.id} is read in the next content run")


async def _change_source(ctx: WebContext, args: argparse.Namespace) -> int:
    match args.action:
        case "add":
            return await _add_source(ctx, args)
        case "enable" | "disable":
            return await _switch_source(ctx, args)
        case "retry":
            return await _retry_source(ctx, args)
        case _:
            assert_never(args.action)


_AREAS: Mapping[str, _Handler] = {
    "status": _show_status,
    "pause": _change_flag,
    "resume": _change_flag,
    "edition": _change_edition,
    "editions": _change_rules,
    "event": _change_event,
    "user": _change_user,
    "users": _change_users,
    "digests": _requeue,
    "suppressions": _lift,
    "source": _change_source,
}


async def execute(ctx: WebContext, args: argparse.Namespace) -> int:
    return await _AREAS[args.area](ctx, args)


async def run(args: argparse.Namespace) -> int:
    database = _common.open_database()

    try:
        return await execute(context.default(database), args)
    except Exception as error:
        # NOTE: Not left to the command line, which logs the text of the error: that of
        # a database can quote an address.
        logger.error(
            "Operator command failed.",
            extra={"error": type(error).__name__, "frames": logging.frames(error)},
        )

        return _failed("the command failed; see the log")
    finally:
        await database.close()
