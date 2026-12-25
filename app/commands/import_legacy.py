import argparse
from pathlib import Path

from app.commands import _common


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("database", type=Path, help="the version 3 SQLite file")

    parser.add_argument(
        "--email", required=True, help="address of the user who gets the preferences"
    )


async def run(args: argparse.Namespace) -> int:
    return _common.not_implemented("import-legacy")
