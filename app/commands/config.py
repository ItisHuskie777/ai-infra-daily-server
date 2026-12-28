import argparse
from datetime import timedelta

from app import config_review
from app import failover
from app import settings
from app.adapters.database import DatabaseError
from app.adapters.database import ImplementsDatabase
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
        "--allow-examples",
        action="store_true",
        help="accept addresses such as example.org, for a test or a trial",
    )


async def _look_at(database: ImplementsDatabase, checked: list[Command]) -> list[str]:
    state = await database.server_state()
    problems: list[str] = []
    roles = {_ROLES[command] for command in checked}

    # One address cannot be right for commands with different roles.
    if len(roles) == 1 and state.role not in roles:
        problems.append(
            f"the address signs in as {state.role}, and this command runs as "
            f"{roles.pop()}"
        )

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


async def _database_problems(checked: list[Command]) -> list[str]:
    database = _common.open_database()

    try:
        found = await database.attempt(lambda: _look_at(database, checked))
    finally:
        await database.close()

    if is_error(found):
        assert found is DatabaseError.FAILED

        return ["it cannot be asked; the log has the reason"]

    return found


def _print(subject: str, problems: list[str]) -> bool:
    print(f"{subject}: {'ok' if problems == [] else 'not ready'}")

    for problem in problems:
        print(f"  {problem}")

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
        is_ready &= _print("database", await _database_problems(checked))

    return _common.OK if is_ready else _common.CONFIGURATION
