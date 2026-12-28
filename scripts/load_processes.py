"""The processes of the load test: the service, the provider and the PostgreSQL server,
what they use of the machine, and the clock they share."""

import asyncio
import json
import os
import signal
import socket
import sys
from asyncio.subprocess import Process
from collections import Counter
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

# The checker is right that the package has no types.
import asyncpg  # type: ignore[import-untyped]
import httpx
from prometheus_client import parser

type Connection = asyncpg.Connection[asyncpg.Record]

_ROOT = Path(__file__).resolve().parent.parent
_AID = str(Path(sys.executable).parent / "aid")
_TICKS_PER_SECOND = os.sysconf("SC_CLK_TCK")
_PAGE = os.sysconf("SC_PAGE_SIZE")
_START_SECONDS = 60.0
# `aid deliver` waits up to 75 seconds for the provider when it is told to end.
_STOP_SECONDS = 90.0
_POLL_SECONDS = 0.2
_SAMPLE_SECONDS = 2.0
PASSWORDS = {
    f"AID_{role.upper()}_PASSWORD": f"load-test-{role}"
    for role in (
        "migrator",
        "api",
        "app",
        "operator",
        "content",
        "maintain",
        "readonly",
    )
}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))

        return int(probe.getsockname()[1])


@dataclass(slots=True)
class Service:
    name: str
    process: Process
    internal_url: str | None


def _process_stat(pid: int) -> list[str] | None:
    """The fields of `/proc/<pid>/stat` after the name; None when it has ended."""

    try:
        text = Path(f"/proc/{pid}/stat").read_text("ascii", errors="replace")
    except OSError:
        # NOTE: A process can end between any check and this.
        return None

    return text.rpartition(")")[2].split()


def _cpu_seconds(stat: Sequence[str], *, with_ended_children: bool = False) -> float:
    ticks = stat[11:15] if with_ended_children else stat[11:13]

    return sum(int(value) for value in ticks) / _TICKS_PER_SECOND


def _memory(pid: int) -> int:
    stat = _process_stat(pid)

    return 0 if stat is None else int(stat[21]) * _PAGE


def _private_memory(pid: int) -> int:
    """Without the pages shared with other processes, such as the shared buffers."""

    try:
        text = Path(f"/proc/{pid}/statm").read_text("ascii")
    except OSError:
        # NOTE: As above.
        return 0

    _, resident, shared, *_ = text.split()

    return (int(resident) - int(shared)) * _PAGE


def _children(pid: int) -> list[int]:
    try:
        text = Path(f"/proc/{pid}/task/{pid}/children").read_text("ascii")
    except OSError:
        # NOTE: As above.
        return []

    return [int(child) for child in text.split()]


@dataclass(slots=True)
class Server:
    """The PostgreSQL server of `scripts/local_postgres.py`, seen as its superuser."""

    url: str
    programs: Path
    data: Path

    @property
    def log(self) -> Path:
        return self.data.parent / "log"

    def url_of(self, role: str) -> str:
        parts = urlsplit(self.url)
        password = PASSWORDS[f"AID_{role.upper()}_PASSWORD"]

        return f"postgresql://aid_{role}:{password}@127.0.0.1:{parts.port}/aid"

    async def connect(self, *, database: str = "aid") -> Connection:
        """For the test itself. No limit on time: seeding takes long."""

        return await asyncpg.connect(
            self.url.removesuffix("/postgres") + f"/{database}", command_timeout=None
        )

    async def restart(self, *, mode: str) -> None:
        """`immediate` ends every process at once, as a crash does, and the server then
        recovers from its log. The options of the first start are kept."""

        process = await asyncio.create_subprocess_exec(
            str(self.programs / "pg_ctl"),
            f"--pgdata={self.data}",
            f"--log={self.log}",
            f"--mode={mode}",
            "--silent",
            "-w",
            "restart",
        )

        await process.wait()

    async def make_database(self) -> bool:
        parts = urlsplit(self.url)

        process = await asyncio.create_subprocess_exec(
            str(_ROOT / "deploy" / "postgres" / "roles.sh"),
            env={
                "PATH": f"{self.programs}:{os.environ['PATH']}",
                "PGHOST": "127.0.0.1",
                "PGPORT": str(parts.port),
                "PGUSER": "postgres",
                "PGPASSWORD": parts.password or "",
                **PASSWORDS,
            },
        )

        return await process.wait() == 0

    async def sample_statements(self, share: float) -> None:
        """Writes that share of the statements of new connections of the service to the
        log, each with its time. The values are left out."""

        connection = await self.connect()

        for name, value in (
            ("log_min_duration_sample", "0" if share > 0 else "-1"),
            ("log_statement_sample_rate", str(share)),
            ("log_parameter_max_length", "0"),
        ):
            for role in ("aid_api", "aid_app", "aid_operator"):
                await connection.execute(f"ALTER ROLE {role} SET {name} = '{value}'")

        await connection.close()

    def cpu_seconds(self) -> float:
        """Of the server and every process it has had."""

        pid = self.pid()
        stat = _process_stat(pid)

        if stat is None:
            return 0.0

        running = [_process_stat(child) for child in _children(pid)]

        return _cpu_seconds(stat, with_ended_children=True) + sum(
            _cpu_seconds(child) for child in running if child is not None
        )

    def memory(self) -> int:
        pid = self.pid()

        return sum(_private_memory(one) for one in (pid, *_children(pid)))

    def pid(self) -> int:
        path = self.data / "postmaster.pid"

        return int(path.read_text("ascii").split()[0]) if path.exists() else 0


@dataclass(slots=True)
class ShiftedClock:
    """The clock of the test database, a fixed step ahead of the real one.

    The delivery takes every decision about time from `app_now()` of the database. A
    step of that function moves the whole service to the next morning, or over a time in
    which nothing happens. Between two steps the clock runs at the normal speed, so no
    duration that is measured is changed by it."""

    server: Server
    # The real time of each step, and how far ahead the database is from then on.
    steps: list[tuple[datetime, timedelta]] = field(default_factory=list)

    def at(self, moment: datetime) -> datetime:
        """The database's time at a moment of the real clock."""

        ahead = timedelta()

        for since, step in self.steps:
            if since <= moment:
                ahead = step

        return moment + ahead

    def now(self) -> datetime:
        return self.at(datetime.now(UTC))

    async def move_to(self, moment: datetime) -> None:
        """MUST NOT be called while a digest is claimed or being sent: a claim would run
        out that a worker still holds."""

        real = datetime.now(UTC)
        ahead = moment - real
        connection = await self.server.connect()

        # The body is that of the baseline, with the step added.
        await connection.execute(
            "CREATE OR REPLACE FUNCTION app_now_plus(seconds DOUBLE PRECISION) "
            "RETURNS TEXT LANGUAGE sql STABLE PARALLEL SAFE RETURN to_char("
            "(statement_timestamp() + make_interval(secs => seconds "
            f"+ {ahead.total_seconds():.6f}::double precision)) AT TIME ZONE 'UTC', "
            """'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')"""
        )

        await connection.close()
        self.steps.append((real, ahead))


async def find_server(url: str) -> Server:
    connection = await asyncpg.connect(url)

    try:
        programs = await connection.fetchval(
            "SELECT setting FROM pg_config WHERE name = 'BINDIR'"
        )

        data = await connection.fetchval("SHOW data_directory")
    finally:
        await connection.close()

    return Server(url=url, programs=Path(programs), data=Path(data))


class Processes:
    """Those of one scenario. What they write goes to one file for each process."""

    __slots__ = ("_environments", "_folder", "_provider_port", "running")

    def __init__(
        self,
        folder: Path,
        environments: Mapping[str, Mapping[str, str]],
        *,
        provider_port: int,
    ) -> None:
        self._folder = folder
        self._environments = environments
        self._provider_port = provider_port
        self.running: dict[str, Service] = {}

    @property
    def record(self) -> Path:
        return self._folder / "accepted.jsonl"

    @property
    def workers(self) -> list[Service]:
        return [
            service
            for name, service in self.running.items()
            if name.startswith("deliver")
        ]

    async def start(self, name: str, *, port: int | None = None) -> Service:
        """`name` is a command of `aid`, with a number after it when there are several.
        `port` is the public one of `serve`."""

        command = name.split("-", maxsplit=1)[0]
        internal_port = free_port()
        environment = {**self._environments[command]}
        environment["INTERNAL_PORT"] = str(internal_port)

        if port is not None:
            environment["API_PORT"] = str(port)

        process = await self._run(name, _AID, command, environment=environment)
        service = Service(name, process, f"http://127.0.0.1:{internal_port}")
        self.running[name] = service

        return service

    async def start_provider(self, *arguments: str) -> None:
        process = await self._run(
            "provider",
            sys.executable,
            "-m",
            "scripts.fake_provider",
            "--port",
            str(self._provider_port),
            "--record",
            str(self.record),
            *arguments,
            environment={},
        )

        self.running["provider"] = Service("provider", process, None)
        await _until_answered(f"http://127.0.0.1:{self._provider_port}/healthz")

    async def start_scanner(self, number: int, *arguments: str) -> Path:
        """Where it writes what it saw, once it is stopped."""

        name = f"scanner-{number}"
        result = self._folder / f"{name}.json"

        process = await self._run(
            name,
            sys.executable,
            "-m",
            "scripts.link_scanner",
            "--result",
            str(result),
            *arguments,
            environment={},
        )

        self.running[name] = Service(name, process, None)

        return result

    async def stop_scanners(self) -> list[int]:
        """How each ended."""

        names = [name for name in self.running if name.startswith("scanner-")]
        scanners = [self.running.pop(name).process for name in names]

        for process in scanners:
            if process.returncode is None:
                process.send_signal(signal.SIGTERM)

        return [await process.wait() for process in scanners]

    async def outcomes(self) -> dict[str, int]:
        """What became of the requests to the provider."""

        async with httpx.AsyncClient(trust_env=False) as client:
            answer = await client.get(
                f"http://127.0.0.1:{self._provider_port}/outcomes"
            )

        return {str(name): int(count) for name, count in answer.json().items()}

    async def kill(self, name: str) -> None:
        """SIGKILL, and a new process in its place at once, as an orchestrator does."""

        service = self.running[name]
        service.process.kill()
        await service.process.wait()
        await self.start(name)

    async def stop(self) -> list[str]:
        """Those that did not end in order. The provider is last: workers that end wait
        for its answers."""

        failures: list[str] = []
        services = [one for one in self.running.values() if one.name != "provider"]

        for service in services:
            if service.process.returncode is None:
                service.process.send_signal(signal.SIGTERM)
            else:
                failures.append(f"{service.name} had ended by itself")

        for service in services:
            try:
                async with asyncio.timeout(_STOP_SECONDS):
                    code = await service.process.wait()
            except TimeoutError:
                failures.append(f"{service.name} did not end after SIGTERM")

                continue

            if code not in {0, -signal.SIGTERM}:
                failures.append(f"{service.name} ended with {code}")

        await self.kill_all()

        return failures

    async def kill_all(self) -> None:
        for service in self.running.values():
            if service.process.returncode is None:
                service.process.kill()
                await service.process.wait()

        self.running.clear()

    async def run(self, *arguments: str, environment: Mapping[str, str]) -> int:
        """A command of `aid` that ends by itself."""

        process = await self._run(
            arguments[0], _AID, *arguments, environment=environment
        )

        return await process.wait()

    async def _run(
        self, name: str, *command: str, environment: Mapping[str, str]
    ) -> Process:
        with (self._folder / f"{name}.log").open("ab") as log:
            return await asyncio.create_subprocess_exec(
                *command,
                cwd=_ROOT,
                env={"PATH": os.environ["PATH"], **environment},
                stdout=log,
                stderr=log,
            )

    def errors(self) -> dict[str, int]:
        """The errors in the logs of the service, by their message."""

        found: Counter[str] = Counter()

        for path in self._folder.glob("*.log"):
            if path.name == "provider.log":
                continue

            for line in path.read_text("utf-8").splitlines():
                if line.startswith("{") and '"level": "ERROR"' in line:
                    found[str(json.loads(line)["message"])] += 1

        return dict(found)


async def _until_answered(url: str) -> bool:
    async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
        for _ in range(int(_START_SECONDS / _POLL_SECONDS)):
            try:
                if (await client.get(url)).status_code == 200:
                    return True
            except httpx.HTTPError:
                # NOTE: The client has no other way to say that nobody listens yet.
                pass

            await asyncio.sleep(_POLL_SECONDS)

    return False


async def until_ready(url: str) -> bool:
    return await _until_answered(f"{url}/readyz")


@dataclass(slots=True)
class Exposed:
    """The metrics of one worker that the report uses."""

    sent: float = 0
    # Upper bound in seconds to the number of builds up to it.
    builds: dict[float, float] = field(default_factory=dict)
    build_seconds: float = 0


async def read_metrics(service: Service) -> Exposed:
    async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
        text = (await client.get(f"{service.internal_url}/metrics")).text

    exposed = Exposed()

    for family in parser.text_string_to_metric_families(text):
        for sample in family.samples:
            match sample.name:
                case "aid_deliveries_total" if sample.labels["state"] == "sent":
                    exposed.sent = sample.value
                case "aid_delivery_build_seconds_bucket":
                    exposed.builds[float(sample.labels["le"])] = sample.value
                case "aid_delivery_build_seconds_sum":
                    exposed.build_seconds = sample.value
                case _:
                    pass

    return exposed


def _busy_seconds() -> float:
    """The processor time of everything on the machine since it started."""

    totals = Path("/proc/stat").read_text("utf-8").splitlines()[0].split()[1:9]
    user, nice, system, _idle, _waiting, *interrupts = (int(one) for one in totals)

    return (user + nice + system + sum(interrupts)) / os.sysconf("SC_CLK_TCK")


class Sampler:
    """Looks at the processes and the connections every two seconds until it is
    stopped."""

    __slots__ = (
        "_connection",
        "_connections",
        "_cpu",
        "_memory",
        "_processes",
        "_server",
        "_task",
    )

    def __init__(self, server: Server, processes: Processes) -> None:
        self._server = server
        self._processes = processes
        self._connection: Connection | None = None
        self._memory: dict[str, int] = {}
        self._connections: dict[str, int] = {}
        self._cpu: list[tuple[datetime, dict[str, float]]] = []
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._connection = await self._server.connect()
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            self._look_at_processes()
            await self._look_at_connections()
            await asyncio.sleep(_SAMPLE_SECONDS)

    def _look_at_processes(self) -> None:
        memory = {"postgresql": self._server.memory()}

        cpu = {
            "whole_machine": _busy_seconds(),
            "postgresql": self._server.cpu_seconds(),
        }

        for name, service in self._processes.running.items():
            memory[name] = _memory(service.process.pid)
            stat = _process_stat(service.process.pid)
            cpu[name] = 0.0 if stat is None else _cpu_seconds(stat)

        self._cpu.append((datetime.now(UTC), cpu))

        for name, amount in memory.items():
            self._memory[name] = max(self._memory.get(name, 0), amount)

    async def _look_at_connections(self) -> None:
        assert self._connection is not None

        try:
            row = await self._connection.fetchrow(
                "SELECT count(*) AS open, "
                "count(*) FILTER (WHERE state <> 'idle') AS busy "
                "FROM pg_stat_activity "
                "WHERE usename IN ('aid_api', 'aid_app', 'aid_operator')"
            )
        except asyncpg.PostgresError, asyncpg.InterfaceError, OSError:
            # NOTE: The test restarts the server, and the driver has no other way to
            # say that it is away.
            self._connection = await _connected_again(self._server)

            return

        for name in ("open", "busy"):
            self._connections[name] = max(self._connections.get(name, 0), row[name])

    async def stop(self) -> None:
        assert self._task is not None
        assert self._connection is not None
        self._task.cancel()
        await asyncio.wait([self._task])
        await self._connection.close()

    def figures(self, begin: datetime, end: datetime) -> dict[str, object]:
        """The highest memory and number of connections seen at all, and the processor
        time used per second between the two moments. A process that was started again
        in between has no processor time."""

        between = [sample for sample in self._cpu if begin <= sample[0] <= end]
        cores: dict[str, float] = {}

        if len(between) >= 2:
            (first_at, first), (last_at, last) = between[0], between[-1]
            seconds = (last_at - first_at).total_seconds()

            cores = {
                name: round((amount - first[name]) / seconds, 3)
                for name, amount in last.items()
                if name in first and amount >= first[name]
            }

        return {
            "memory_mb": {
                name: round(amount / 1e6) for name, amount in self._memory.items()
            },
            "connections_of_the_service": self._connections,
            "processor_cores_used": cores,
        }


async def _connected_again(server: Server) -> Connection:
    while True:
        try:
            return await server.connect()
        except asyncpg.PostgresError, OSError:
            # NOTE: The driver has no other way to say that nobody listens yet.
            await asyncio.sleep(_POLL_SECONDS)
