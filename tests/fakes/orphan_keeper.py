"""The command of the content run, in whose place one child is run that starts a process
in a session of its own and ends. Prints the id of that process, and what became of a
process that the service itself had started."""

import argparse
import asyncio
import subprocess
import sys

from app.adapters import child
from app.commands import content
from app.content.context import ContentContext
from app.content.run import ContentRunResult
from app.content_figures import ContentFigures
from app.content_figures import ContentOutcome

# It ends by itself after a while, should nobody find it.
_LEAVES_ONE_BEHIND = """
import os, time
if (middle := os.fork()) == 0:
    os.setsid()
    if (left := os.fork()) == 0:
        os.close(0)
        os.close(1)
        os.close(2)
        time.sleep(120)
    else:
        os.write(1, b"%d" % left)
    os._exit(0)
os.waitpid(middle, 0)
"""


async def _run_content(_: ContentContext, *, dry_run: bool) -> ContentRunResult:
    output = await child.run(
        (sys.executable, "-c", _LEAVES_ONE_BEHIND),
        request=b"",
        environment={},
        max_output_bytes=100,
    )

    assert dry_run
    assert isinstance(output, bytes)
    sys.stdout.write(f"left:{output.decode()}\n")

    return ContentRunResult(
        run_id="r1", figures=ContentFigures(outcome=ContentOutcome.DRY_RUN)
    )


if __name__ == "__main__":
    content.content_run.run_content = _run_content
    own = subprocess.Popen(["sleep", "120"])

    try:
        asyncio.run(content.run(argparse.Namespace(once=True, dry_run=True)))
        sys.stdout.write("own:alive\n" if own.poll() is None else "own:ended\n")
    finally:
        own.kill()
        own.wait()
