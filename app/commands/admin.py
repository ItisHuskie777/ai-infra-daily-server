import argparse
from pathlib import Path

from app import metrics
from app.commands import _common
from app.models import Language
from app.models import SourceCategory

type _Actions = argparse._SubParsersAction[argparse.ArgumentParser]


def _actor(text: str) -> str:
    """The name goes into the audit log, one line per entry."""
    if text.strip() == "" or not text.isprintable():
        # NOTE: argparse asks a type function to reject a value by this exception.
        raise argparse.ArgumentTypeError("must be a name")

    return text.strip()


def _add(actions: _Actions, name: str, text: str) -> argparse.ArgumentParser:
    """Every leaf command goes through here, so none can leave out who ran it."""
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

    events = _group(areas, "event", "take one event out of an edition")
    unpublish = _add(events, "unpublish", "leave the event out of digests from now on")
    unpublish.add_argument("edition")
    unpublish.add_argument("event")


def _configure_users(areas: _Actions) -> None:
    user = _group(areas, "user", "act on one user")
    _add(user, "suspend", "stop every digest to the user").add_argument("email")
    canary = _add(user, "canary", "give the user each edition first")
    canary.add_argument("email")
    canary.add_argument("--off", action="store_true", help="take the user out again")
    _add(user, "delete", "delete the account").add_argument("email")
    _add(user, "export", "print what is stored about the user").add_argument("email")
    users = _group(areas, "users", "act on many users")
    deprovision = _add(users, "deprovision", "delete the accounts of a list")
    deprovision.add_argument(
        "--file", required=True, type=Path, help="one address per line"
    )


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


def configure(parser: argparse.ArgumentParser) -> None:
    areas = parser.add_subparsers(dest="area", required=True)

    for name, text in (
        ("pause", "set a system flag"),
        ("resume", "clear a system flag"),
    ):
        _add(areas, name, text).add_argument("flag", choices=metrics.FLAGS)

    _configure_editions(areas)
    _configure_users(areas)
    _configure_sources(areas)


async def run(args: argparse.Namespace) -> int:
    return _common.not_implemented("admin")
