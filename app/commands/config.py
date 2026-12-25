import argparse

from app import settings
from app.commands import _common
from app.settings import Command

_COMMANDS: tuple[Command, ...] = tuple(settings.REQUIRED)


def configure(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)

    check = actions.add_parser(
        "check", help="print what each command is missing; exits 3 if anything is"
    )

    check.add_argument(
        "--command",
        dest="checked",
        action="append",
        choices=_COMMANDS,
        help="check this command only; may be repeated",
    )


async def run(args: argparse.Namespace) -> int:
    """Without `--command` it checks all of them, which only a shell that has every
    secret can pass; a container checks the command it runs."""

    checked: list[Command] = args.checked or list(_COMMANDS)
    code = _common.OK

    for command in checked:
        problems = settings.require(command)
        print(f"{command}: {'ok' if problems == () else 'not ready'}")

        for problem in problems:
            print(f"  {problem}")

        if problems:
            code = _common.CONFIGURATION

    return code
