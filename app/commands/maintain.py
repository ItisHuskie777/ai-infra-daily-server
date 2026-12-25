import argparse

from app.commands import _common


async def run(args: argparse.Namespace) -> int:
    return _common.not_implemented("maintain")
