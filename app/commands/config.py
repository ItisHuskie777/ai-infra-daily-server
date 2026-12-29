import argparse
from collections.abc import Sequence
from datetime import timedelta
from typing import NamedTuple

from app import config_review
from app import failover
from app import settings
from app.adapters.database import DatabaseError
from app.adapters.database import ImplementsDatabase
from app.adapters.database import Login
from app.commands import _common
from app.repositories.edition_rules import EditionRulesRepository
from app.repositories.schema_version import SchemaVersionRepository
from app.result import is_error
from app.settings import Command
from app.web import readiness

_MINUTE = timedelta(minutes=1)
_COMMANDS: tuple[Command, ...] = tuple(settings.REQUIRED)
# As `deploy/postgres/roles.sh` makes them.
_ROLES: dict[Command, str] = {
    "migrate": "aid_migrator",
    "serve": "aid_api",
    "deliver": "aid_app",
    "content": "aid_content",
    "maintain": "aid_maintain",
    "admin": "aid_operator",
    "import-legacy": "aid_operator",
}
# Those that no command of the service uses.
_ROLES_OF_OTHERS = frozenset({"aid_readonly", "aid_departures"})


class _Found(NamedTuple):
    problems: list[str]
    # What may be right all the same, and stops no release.
    warnings: list[str]


def configure(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)

    check = actions.add_parser(
        "check",
        help="print what is missing, malformed, misspelt or still an example; "
        "exits 3 if anything is",
    )

    check.add_argument(
        "--command",
        dest="checked",
        action="append",
        choices=_COMMANDS,
        help="check this command only; may be repeated",
    )

    check.add_argument(
        "--database",
        action="store_true",
        help="also ask the database whether it is what the service needs",
    )

    check.add_argument(
        "--connections",
        type=int,
        metavar="N",
        help="with --database: warn if the server has room for fewer connections than "
        "the whole deployment opens at most",
    )

    check.add_argument(
        "--allow-examples",
        action="store_true",
        help="accept addresses such as example.org, for a test or a trial",
    )


def _login_problems(login: Login, wanted: str) -> list[str]:
    """A second login that is a member of the role is as good: a password is replaced
    without a gap that way (docs/operations/runbooks/secret-rotation.md)."""

    if login.is_superuser:
        return ["the address signs in as a superuser, whom no right of a role limits"]

    if wanted not in login.has_rights_of:
        return [
            f"the address signs in as {login.role}, and this command runs as {wanted}"
        ]

    others = (_ROLES_OF_OTHERS | set(_ROLES.values())) - {wanted}
    too_many = sorted(others & login.belongs_to)

    if too_many:
        return [
            f"the address signs in as {login.role}, which is also a member of "
            f"{', '.join(too_many)}; this command runs as {wanted} alone"
        ]

    if wanted == _ROLES["migrate"] != login.role:
        return [
            f"the address signs in as {login.role}, which would own the tables it "
            f"makes; `ALTER ROLE {login.role} SET role = '{wanted}'` prevents that"
        ]

    return []


def _connection_warnings(login: Login, needed: int | None) -> list[str]:
    if needed is None or login.connections >= needed:
        return []

    return [
        f"the server lets the service open {login.connections} connections "
        f"(max_connections less those it reserves), and this deployment opens "
        f"{needed} at most"
    ]


async def _look_at(database: ImplementsDatabase, checked: list[Command]) -> list[str]:
    state = await database.server_state()
    problems: list[str] = []

    if not await database.confirms_commits():
        problems.append(
            "it confirms no commit within seconds; its synchronous standby may be away"
        )

    if "deliver" in checked and failover.loses_commits(state):
        problems.append(
            "no standby is synchronous (synchronous_standby_names is empty), so a "
            "failover would mail digests twice; see DATABASE_REPLICATION"
        )

    # The migration is what brings the schema to its version.
    if checked == ["migrate"]:
        return problems

    if "content" in checked:
        least = await EditionRulesRepository(database).min_hold()

        if least > timedelta(minutes=settings.CANARY_HOLD_MINUTES):
            problems.append(
                f"the database holds an edition for {least / _MINUTE:g} minutes at "
                f"least, and CANARY_HOLD_MINUTES is {settings.CANARY_HOLD_MINUTES}; "
                "`aid admin editions min-hold` changes the first"
            )

    version = await SchemaVersionRepository(database).current()

    if not readiness.SCHEMA_MIN <= version <= readiness.SCHEMA_MAX:
        problems.append(
            f"the schema has version {version}, and this release needs "
            f"{readiness.SCHEMA_MIN} to {readiness.SCHEMA_MAX}"
        )

    return problems


async def _ask(
    database: ImplementsDatabase, checked: list[Command], needed: int | None
) -> _Found:
    login = await database.login()
    roles = {_ROLES[command] for command in checked}
    # One address cannot be right for commands with different roles.
    problems = _login_problems(login, roles.pop()) if len(roles) == 1 else []
    problems.extend(await _look_at(database, checked))

    return _Found(problems, _connection_warnings(login, needed))


async def _look_into_database(checked: list[Command], needed: int | None) -> _Found:
    database = _common.open_database()

    try:
        found = await database.attempt(lambda: _ask(database, checked, needed))
    finally:
        await database.close()

    if is_error(found):
        assert found is DatabaseError.FAILED

        return _Found(["it cannot be asked; the log has the reason"], [])

    return found


def _print(subject: str, problems: list[str], warnings: Sequence[str] = ()) -> bool:
    print(f"{subject}: {'ok' if problems == [] else 'not ready'}")

    for problem in problems:
        print(f"  {problem}")

    for warning in warnings:
        print(f"  warning: {warning}")

    return problems == []


async def run(args: argparse.Namespace) -> int:
    """Without `--command` it checks all of them, which only a shell that has every
    secret can pass; a container checks the command it runs."""

    checked: list[Command] = args.checked or list(_COMMANDS)
    is_ready = True

    for command in checked:
        problems = list(settings.require(command))

        if not args.allow_examples:
            problems.extend(config_review.examples(command))

        is_ready &= _print(command, problems)

    misspelt = config_review.misspelt()

    if misspelt:
        is_ready &= _print("environment", misspelt)

    if args.database:
        found = await _look_into_database(checked, args.connections)
        is_ready &= _print("database", *found)

    return _common.OK if is_ready else _common.CONFIGURATION
