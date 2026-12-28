import asyncio
import ctypes
import os
import resource
import signal
import sys
from collections.abc import Mapping
from collections.abc import Sequence
from typing import override

from app.models import Model
from app.result import OnSuccess
from app.result import ServiceError

# The numbers of <linux/prctl.h>.
_PR_SET_PDEATHSIG = 1
_PR_SET_DUMPABLE = 4
# With this status a child says that it hit its limit of memory, which Python reports as
# an exception and the system not at all.
_EXIT_OUT_OF_MEMORY = 71
_CHUNK = 65_536


class ChildError(ServiceError):
    OUT_OF_MEMORY = "out_of_memory"
    OUT_OF_PROCESSOR_TIME = "out_of_processor_time"
    TOO_MUCH_OUTPUT = "too_much_output"
    CRASHED = "crashed"

    @override
    def service(self) -> str:
        return "child"


class Limits(Model):
    memory_bytes: int
    cpu_seconds: int


async def run(
    command: Sequence[str],
    *,
    request: bytes,
    environment: Mapping[str, str],
    max_output_bytes: int,
) -> OnSuccess[bytes]:
    """Starts `command` with this environment and no other, writes `request` to its
    standard input and returns what it wrote to its standard output. The child and all
    it started are killed when the caller is cancelled, so a deadline around this call
    holds whatever the child is busy with."""

    _hide_this_process()

    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        env=dict(environment),
        start_new_session=True,
    )

    try:
        await _write(process, request)
        output = await _read(process, max_output_bytes)

        if output is None:
            return ChildError.TOO_MUCH_OUTPUT

        status = await process.wait()
    finally:
        _kill_group(process.pid)
        await process.wait()

    match status:
        case 0:
            return output
        case s if s == _EXIT_OUT_OF_MEMORY:
            return ChildError.OUT_OF_MEMORY
        case s if s == -signal.SIGXCPU:
            return ChildError.OUT_OF_PROCESSOR_TIME
        case _:
            return ChildError.CRASHED


def confine(limits: Limits) -> None:
    """Called by a child before it reads what a stranger wrote: it ends with its parent,
    cannot be looked into by its siblings, and cannot raise its limits again."""

    _prctl(_PR_SET_PDEATHSIG, signal.SIGKILL)
    _hide_this_process()
    # NOTE: Of all data, not of address space, of which the C library and a browser
    # reserve much more than they use.
    resource.setrlimit(resource.RLIMIT_DATA, (limits.memory_bytes,) * 2)

    # NOTE: The second limit is for a process that ignores the signal of the first.
    resource.setrlimit(
        resource.RLIMIT_CPU, (limits.cpu_seconds, limits.cpu_seconds + 1)
    )

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def exit_out_of_memory() -> None:
    # NOTE: At once. An orderly end would need memory.
    os._exit(_EXIT_OUT_OF_MEMORY)


def python_module(name: str) -> tuple[str, ...]:
    """The command that runs a module of the service. `-I` keeps the working directory
    and the variables of Python out of it."""

    return (sys.executable, "-I", "-B", "-m", name)


def _prctl(option: int, value: int) -> None:
    ctypes.CDLL(None).prctl(option, value, 0, 0, 0)


def _hide_this_process() -> None:
    """Processes of one user can read each other's environment and memory in /proc,
    where the credentials are that a child is not given."""

    _prctl(_PR_SET_DUMPABLE, 0)


async def _write(process: asyncio.subprocess.Process, request: bytes) -> None:
    writer = process.stdin
    assert writer is not None

    try:
        writer.write(request)
        await writer.drain()
    except BrokenPipeError, ConnectionResetError:
        # NOTE: The child ended before it read this; its status says why.
        return
    finally:
        writer.close()


async def _read(process: asyncio.subprocess.Process, limit: int) -> bytes | None:
    reader = process.stdout
    assert reader is not None
    output = bytearray()

    while chunk := await reader.read(_CHUNK):
        output += chunk

        if len(output) > limit:
            return None

    return bytes(output)


def _kill_group(leader: int) -> None:
    try:
        os.killpg(leader, signal.SIGKILL)
    except ProcessLookupError:
        # NOTE: The usual case: all of them have ended.
        return
