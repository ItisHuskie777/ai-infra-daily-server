"""Runs one child that starts a process in a session of its own and ends, as the
content run would run it, and prints what is left afterwards."""

import asyncio
import subprocess
import sys

from app.adapters import child

_LEAVES_ONE_BEHIND = """
import os, time
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        os.close(0)
        os.close(1)
        os.close(2)
        time.sleep(300)
    os._exit(0)
time.sleep(0.5)
print("left:1", end="")
"""


async def _main(own: subprocess.Popen[bytes]) -> None:
    child.adopt_orphans()

    output = await child.run(
        (sys.executable, "-c", _LEAVES_ONE_BEHIND),
        request=b"",
        environment={},
        max_output_bytes=100,
    )

    assert isinstance(output, bytes)
    state = "alive" if own.poll() is None else "ended"

    sys.stdout.write(f"{output.decode()} own:{state} orphans:{len(child._orphans())}\n")


if __name__ == "__main__":
    with subprocess.Popen(["sleep", "300"]) as sleeper:
        asyncio.run(_main(sleeper))
        sleeper.kill()
