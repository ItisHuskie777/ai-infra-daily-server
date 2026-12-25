import argparse
import asyncio
import os
import sys
from collections.abc import Callable
from collections.abc import Coroutine

from app import logging
from app import settings
from app.commands import CONFIGURATION
from app.commands import FAILED
from app.commands import admin
from app.commands import config
from app.commands import content
from app.commands import deliver
from app.commands import import_legacy
from app.commands import maintain
from app.commands import migrate
from app.commands import serve
from app.version import VERSION

type Run = Callable[[argparse.Namespace], Coroutine[None, None, int]]

logger = logging.get_logger(__name__)

# The conventional exit status of a process stopped by SIGTERM.
_EXIT_TERMINATED = 143
_COMMANDS: dict[settings.Command, Run] = {
    "migrate": migrate.run,
    "serve": serve.run,
    "deliver": deliver.run,
    "content": content.run,
    "maintain": maintain.run,
    "admin": admin.run,
    "import-legacy": import_legacy.run,
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="aid", description="AI Infra Daily")
    parser.add_argument("--version", action="version", version=f"aid {VERSION}")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="apply pending database migrations")
    commands.add_parser("serve", help="serve the pages and the API, until stopped")
    commands.add_parser("deliver", help="send the digests that are due, until stopped")

    content.configure(
        commands.add_parser("content", help="collect the news and publish an edition")
    )

    commands.add_parser("maintain", help="delete what is past its retention")
    config.configure(commands.add_parser("config", help="check the settings"))

    admin.configure(
        commands.add_parser("admin", help="operator commands, each written to a log")
    )

    import_legacy.configure(
        commands.add_parser(
            "import-legacy",
            help="add a user with the preferences of version 3 and mail a link",
        )
    )

    return parser


def _stop_unless_configured(command: settings.Command) -> None:
    problems = settings.require(command)

    if not problems:
        return

    for problem in problems:
        print(f"configuration: {problem}", file=sys.stderr)

    sys.exit(CONFIGURATION)


def _finish(work: Coroutine[None, None, int]) -> None:
    try:
        code = asyncio.run(work)
    except asyncio.CancelledError:
        sys.exit(_EXIT_TERMINATED)
    except Exception:
        # NOTE: An exception that leaves here is printed by the interpreter as it is.
        # Its text is a library's and can quote a key or a cookie, so it goes through
        # the log, which takes them out.
        logger.exception("Command crashed.")
        sys.exit(FAILED)

    if code != 0:
        sys.exit(code)


def main() -> None:
    # NOTE: What an operator exports holds the data of a reader; on a shared host it
    # must not be readable by other accounts.
    os.umask(0o077)
    args = _build_parser().parse_args()
    logging.configure(level=settings.LOG_LEVEL)

    if args.command == "config":
        _finish(config.run(args))

        return

    # NOTE: The parser accepts these names and no other.
    name = next(command for command in _COMMANDS if command == args.command)
    _stop_unless_configured(name)
    _finish(_COMMANDS[name](args))
