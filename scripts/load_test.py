"""Delivers mornings of digests with the real commands and judges them.

    # About a minute and a half, for CI: 500 readers, one clean morning.
    uv run python -m scripts.load_test --scale 0.01 --scenario clean

    # Everything with 50,000 readers. It takes hours and wants the machine for itself.
    uv run python -m scripts.load_test --folder reports/load/full

It starts a private PostgreSQL server that waits for the disk, makes the roles, runs
`aid migrate`, writes readers with a month of digests (`scripts/load_seed.py`), and then
runs each scenario as the next morning of the same service: `aid deliver` as often as
`--workers` says, `aid serve` where it is needed, and `scripts/fake_provider.py`.

- `clean`: nothing goes wrong, at the default rates of `app/settings.py`.
- `capacity`: the same with a provider and a send rate that are no limit, once for each
  number in `--capacity-workers`. It measures our side.
- `faults`: workers are killed four times, PostgreSQL crashes once, and the provider
  answers with 5xx, with 429, or not at all after it accepted.
- `late`: the edition is published ten minutes after the hour.
- `hold`: an operator holds the edition during the peak and releases it again.
- `web`: `aid serve` answers sign-ups, preference changes, unsubscribes and scanners of
  links while the digests go out.
- `gateway`: a mail gateway opens every link of every digest as it arrives, at three
  `aid serve` (`scripts/link_scanner.py`).

Every scenario passes only if the provider's record shows exactly one digest for each
reader who was due and none for anybody else, 99 % of them came within 45 minutes of the
time they were due, and the 95th percentile of a build is within 50 ms.
The other conditions stand with each scenario in `scripts/load_scenarios.py`. A scenario
that could not do what it is for, such as a fault that never happened, fails too.

Where time is shortened, and why the results still hold:

- Every reader is due in the same hour, 60 % of them in one zone. In a real company the
  other zones are due at other hours, so this is harder than a real morning.
- The clock of the database is moved over hours in which no digest is claimed or being
  sent: the night, the half hour between the canary readers and the others, and the wait
  for a late edition. It is never moved while a claim or a request is open, and runs at
  the normal speed in between, so no measured duration contains a step. The faults are
  therefore waited out in full: three minutes for the claims of a killed worker.
- With `--scale` below 1 the readers are fewer, and the minutes over which they fall
  due shrink with them, but not below one. The rates stay. Such a run checks the
  behaviour; it measures nothing.

The results are in `results.json` in the folder, with the logs and the provider's record
of each scenario. It exits with 1 when a scenario failed."""

import argparse
import asyncio
import json
import os
import platform
import random
import sys
import time
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path

from scripts import load_checks
from scripts import load_processes
from scripts import load_seed
from scripts import local_postgres
from scripts import smoke_test
from scripts.load_morning import READERS
from scripts.load_morning import Plan
from scripts.load_morning import Stage
from scripts.load_morning import say
from scripts.load_processes import Processes
from scripts.load_processes import Server
from scripts.load_processes import ShiftedClock
from scripts.load_scenarios import SCENARIOS
from scripts.load_scenarios import run_scenario
from scripts.load_seed import Edition

_ROOT = Path(__file__).resolve().parent.parent


# The server of the tests has buffers for tests. These are for a database of some
# gigabytes on a machine that others use too.
_SERVER = {"shared_buffers": "1GB", "max_wal_size": "4GB", "log_timezone": "UTC"}


_DURABLE = ("fsync", "synchronous_commit", "full_page_writes")


async def _server_settings(server: Server) -> dict[str, str]:
    connection = await server.connect(database="postgres")

    shown = {
        name: str(await connection.fetchval(f"SHOW {name}"))
        for name in ("server_version", "max_connections", *_DURABLE, *_SERVER)
    }

    await connection.close()

    return shown


async def _prepare(plan: Plan, server: Server) -> Stage | None:
    """None when the database could not be made."""

    if not await server.make_database():
        return None

    provider_port = local_postgres.free_port()

    environments = smoke_test.environments(
        api_url=server.url_of("api"),
        app_url=server.url_of("app"),
        provider_url=f"http://127.0.0.1:{provider_port}",
    )

    processes = Processes(plan.folder, environments, provider_port=provider_port)
    migrator = {"DATABASE_URL": server.url_of("migrator")}

    if await processes.run("migrate", environment=migrator) != 0:
        return None

    connection = await server.connect()
    now = datetime.now(UTC)
    top = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    chance = random.Random(0)

    await load_seed.write_company(
        connection,
        chance,
        readers=plan.readers,
        top=top,
        email_key=environments["deliver"]["EMAIL_HMAC_KEYS"],
    )

    edition: Edition | None = None

    for days_ago in range(load_seed.HISTORY_DAYS, 0, -1):
        edition = load_seed.next_edition(chance, edition)

        await load_seed.write_past(
            connection, chance, edition, days_ago=days_ago, top=top
        )

        if days_ago % 5 == 0:
            say(f"seeding: {days_ago} days of history are left")

    assert edition is not None
    await connection.close()

    return Stage(
        plan=plan,
        server=server,
        clock=ShiftedClock(server),
        chance=chance,
        environments=environments,
        provider_port=provider_port,
        first_top=top,
        edition=edition,
    )


async def _seeded(stage: Stage) -> dict[str, object]:
    connection = await stage.server.connect()

    row = await connection.fetchrow(
        "SELECT (SELECT count(*) FROM users) AS accounts, "
        "(SELECT count(*) FROM deliveries) AS deliveries, "
        "(SELECT count(*) FROM email_events) AS email_events, "
        "pg_total_relation_size('deliveries') AS deliveries_bytes, "
        "pg_database_size(current_database()) AS database_bytes, "
        "(SELECT avg(length(view_json)) FROM edition_entries) AS view, "
        "(SELECT max(length(view_json)) FROM edition_entries) AS largest"
    )

    zones = await connection.fetchval(
        "SELECT avg((timezone = $1)::int) FROM users WHERE email LIKE 'due-%'",
        load_seed.MAIN_ZONE,
    )

    tables = await connection.fetch(
        "SELECT relname, pg_total_relation_size(oid) AS bytes FROM pg_class "
        "WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace "
        "ORDER BY bytes DESC LIMIT 6"
    )

    await connection.close()

    return {
        "readers_due": stage.plan.readers,
        "accounts": row["accounts"],
        "deliveries": row["deliveries"],
        "email_events": row["email_events"],
        "deliveries_mb": round(row["deliveries_bytes"] / 1e6),
        "database_mb": round(row["database_bytes"] / 1e6),
        "largest_tables_mb": {
            table["relname"]: round(table["bytes"] / 1e6) for table in tables
        },
        "entries_of_an_edition": load_seed.ENTRIES,
        "view_characters_mean": round(row["view"]),
        "view_characters_max": row["largest"],
        "share_in_one_zone": round(float(zones), 3),
        "jitter_minutes": stage.plan.jitter_minutes,
    }


def _machine() -> dict[str, object]:
    models = [
        line.partition(":")[2].strip()
        for line in Path("/proc/cpuinfo").read_text("utf-8").splitlines()
        if line.startswith("model name")
    ]

    return {
        "processor": models[0] if models else platform.machine(),
        "cores": os.cpu_count(),
        "memory_gb": round(
            os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1e9, 1
        ),
        "kernel": platform.release(),
        "python": platform.python_version(),
        "load_before": os.getloadavg(),
    }


async def _commit() -> str:
    process = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(_ROOT),
        "describe",
        "--always",
        "--dirty",
        stdout=asyncio.subprocess.PIPE,
    )

    output, _ = await process.communicate()

    return output.decode().strip()


def _capacity_of(results: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """The table for the number of workers that was measured first."""

    for result in results:
        speed = result.get("speed")

        if str(result["scenario"]).startswith("capacity") and isinstance(speed, dict):
            measured = float(speed["digests_per_second"])

            return {
                "workers": result["workers"],
                "digests_per_second": measured,
                "table": load_checks.provider_table(capacity=measured),
            }

    return {"table": load_checks.provider_table(capacity=0)}


async def load_test(plan: Plan, url: str, scenarios: Sequence[str]) -> bool:
    server = await load_processes.find_server(url)
    results: list[dict[str, object]] = []

    report: dict[str, object] = {
        "commit": await _commit(),
        "started_at": datetime.now(UTC).isoformat(),
        "machine": _machine(),
        "is_measurement": not plan.is_small,
        "postgresql": await _server_settings(server),
        "scenarios": results,
    }

    say(f"seeding {plan.readers} readers")
    started = time.monotonic()
    stage = await _prepare(plan, server)

    if stage is None:
        say("the database could not be made")

        return False

    report["seed"] = await _seeded(stage)
    say(f"seeded in {time.monotonic() - started:.0f} s: {report['seed']}")

    for name in scenarios:
        results.extend(await run_scenario(stage, name))
        report["provider_rate"] = _capacity_of(results)
        # After each one, so that a run that is interrupted leaves what it found.
        (plan.folder / "postgresql.log").write_bytes(server.log.read_bytes())

        (plan.folder / "results.json").write_text(
            json.dumps(report, indent=2, default=str) + "\n", "utf-8"
        )

    return all(result["passed"] for result in results)


def _positive(text: str) -> int:
    value = int(text)

    if value < 1:
        # NOTE: argparse asks a type function to reject a value by this exception.
        raise argparse.ArgumentTypeError("must be 1 or more")

    return value


def _scale(text: str) -> float:
    value = float(text)

    if not 0.004 <= value <= 4:
        # NOTE: As above.
        raise argparse.ArgumentTypeError("must be from 0.004 to 4")

    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="load_test")

    parser.add_argument(
        "--scale", type=_scale, default=1.0, help="1 stands for 50,000 readers"
    )

    parser.add_argument(
        "--scenario", action="append", choices=SCENARIOS, help="default: all of them"
    )

    parser.add_argument("--workers", type=_positive, default=2)

    parser.add_argument(
        "--capacity-workers", type=_positive, nargs="+", default=[2], metavar="N"
    )

    parser.add_argument(
        "--folder",
        type=Path,
        default=Path("reports/load") / f"{datetime.now():%Y%m%d-%H%M%S}",
        help="for the results; must not exist",
    )

    return parser


def main() -> None:
    args = build_parser().parse_args()
    folder: Path = args.folder.resolve()
    folder.mkdir(parents=True)

    plan = Plan(
        readers=round(READERS * args.scale),
        workers=args.workers,
        capacity_workers=tuple(args.capacity_workers),
        folder=folder,
    )

    with local_postgres.running(durable=True, changes=_SERVER) as url:
        passed = asyncio.run(load_test(plan, url, args.scenario or SCENARIOS))

    say(f"results: {folder / 'results.json'}")
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
