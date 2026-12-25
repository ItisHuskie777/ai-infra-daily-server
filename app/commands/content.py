import argparse

from app.commands import _common


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--once", action="store_true", help="run once and exit, as the timer does"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="assemble an edition but publish nothing"
    )


async def run(args: argparse.Namespace) -> int:
    return _common.not_implemented("content")
