"""The scenarios of the load test. The docstring of each says when it passes, besides
the conditions of `scripts/load_verdict.py` that all of them have."""

import asyncio
import json
import math
import os
import time
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path

from app import keys
from app import links
from app import settings
from app.adapters.postgres import PostgresDatabase
from app.keys import KeyPurpose
from app.links import FeedbackClaims
from app.models import FeedbackSignal
from app.models import ReaderLanguage
from app.repositories.editions import EditionRepository
from app.timestamps import to_iso
from scripts import load_checks
from scripts import load_processes
from scripts.load_morning import Due
from scripts.load_morning import Morning
from scripts.load_morning import Stage
from scripts.load_morning import are_all_queued
from scripts.load_morning import open_morning
from scripts.load_morning import peak
from scripts.load_morning import say
from scripts.load_morning import skip_to
from scripts.load_morning import start_workers
from scripts.load_morning import until_canaries_are_done
from scripts.load_morning import until_done
from scripts.load_morning import until_share
from scripts.load_morning import wait_for
from scripts.load_traffic import P95_SECONDS
from scripts.load_traffic import SESSIONS
from scripts.load_traffic import Traffic
from scripts.load_traffic import write_sessions
from scripts.load_verdict import judge

# The provider of the clean morning: Resend's kind of limit, and a usual time to answer.
_PROVIDER = ("--requests-per-second", "10", "--latency-ms", "250")


_NO_LIMIT = ("--requests-per-second", "1000", "--latency-ms", "250")


_KILL_AT = (0.15, 0.3, 0.6, 0.75)


_CRASH_AT = 0.45


_HOLD_AT = 0.3


_LATE = timedelta(minutes=10)


# The one before it is stale, so everybody gets the late edition this long after the
# canary readers and not after `CANARY_HOLD_MINUTES`.
_LATE_HOLD = timedelta(minutes=10)
_RELEASE_MARGIN = timedelta(minutes=1)


_LEFT_EARLY_SHARE = 0.01


_FAULTS = (
    "failed_before_accepting",
    "failed_after_accepting",
    "throttled_at_random",
    "stalled_after_accepting",
)


_REFUSED = "Email provider refused a batch."


# A gateway opens each of the 24 links of a digest, and 45 digests go out in a second.
_LINKS_OF_A_DIGEST = 24
_SCANS_PER_SECOND = 1_100
_SCANNED_APIS = 3
_SCANNED_PATHS = 24_000
_SIGNALS = tuple(FeedbackSignal)


type Scenario = Callable[[Morning], Awaitable[None]]


async def _clean(morning: Morning) -> None:
    """Passes when nobody is late and no process logged an error, but for requests that
    the provider refused, which are counted with its answers."""

    await start_workers(morning, *_PROVIDER, workers=morning.stage.plan.workers)
    await peak(morning)
    await judge(morning)
    errors = morning.processes.errors()
    errors.pop(_REFUSED, None)

    if errors:
        morning.failures.append(f"errors were logged: {errors}")


def _capacity(workers: int) -> Scenario:
    async def scenario(morning: Morning) -> None:
        """Everybody is due at once, so the queue is never empty before the end."""

        await start_workers(morning, *_NO_LIMIT, workers=workers)
        await peak(morning)
        await judge(morning)

    return scenario


async def _break_things(morning: Morning) -> int:
    kills = 0

    for share in sorted((*_KILL_AT, _CRASH_AT)):
        await until_share(morning, share)

        if share == _CRASH_AT:
            say(f"{morning.name}: PostgreSQL crashes")
            await morning.stage.server.restart(mode="immediate")

            continue

        name = f"deliver-{kills % morning.stage.plan.workers + 1}"
        say(f"{morning.name}: kill -9 of {name}")
        await morning.processes.kill(name)
        kills += 1

    return kills


async def _faults(morning: Morning) -> None:
    """Passes when the objective is met all the same, and every fault did happen."""

    # A small run has few requests, so more of them have to fail. With this seed every
    # kind of fault is among the first 40.
    rates = (
        ("0.1", "0.05", "0.03")
        if morning.stage.plan.is_small
        else ("0.05", "0.02", "0.01")
    )

    await start_workers(
        morning,
        *_PROVIDER,
        "--error-rate",
        rates[0],
        "--throttle-rate",
        rates[1],
        "--stall-rate",
        rates[2],
        "--seed",
        "3",
        workers=morning.stage.plan.workers,
    )

    await until_canaries_are_done(morning)
    await skip_to(morning, morning.top - timedelta(seconds=2))
    kills = await _break_things(morning)
    # The crash took this connection too.
    morning.connection = await morning.stage.server.connect()
    await until_done(morning)
    await judge(morning)
    outcomes = await morning.processes.outcomes()

    morning.failures.extend(
        f"not exercised: the provider had no request that {name}"
        for name in _FAULTS
        if outcomes.get(name, 0) == 0
    )

    repeated = await morning.connection.fetchrow(
        "SELECT (SELECT count(*) FROM send_batches WHERE attempts > 1 "
        "AND created_at >= $1) AS batches, (SELECT count(*) FROM deliveries "
        "WHERE claim_epoch > 1 AND created_at >= $1) AS deliveries",
        to_iso(morning.top - timedelta(hours=1)),
    )

    morning.figures["faults"] = {
        "kills": kills,
        "crashes_of_postgresql": 1,
        "batches_asked_for_again": repeated["batches"],
        "deliveries_claimed_again": repeated["deliveries"],
        "errors_logged": morning.processes.errors(),
    }


async def _late(morning: Morning) -> None:
    """Passes when the objective is met all the same, everybody gets the late edition,
    nobody anything before its short hold ended, and the first ones right after it."""

    stage = morning.stage
    await start_workers(morning, *_PROVIDER, workers=stage.plan.workers)
    await skip_to(morning, morning.top - timedelta(seconds=2))

    async def are_queued() -> bool:
        return await are_all_queued(morning)

    await wait_for(morning, are_queued, what="the queue to fill")

    if early := morning.record.digests():
        morning.failures.append(f"{len(early)} digests came from an old edition")

    await skip_to(morning, morning.top + _LATE)
    database = PostgresDatabase(stage.server.url_of("content"))

    was_published = await EditionRepository(database).publish(
        morning.edition.id, hold=timedelta(minutes=settings.CANARY_HOLD_MINUTES)
    )

    await database.close()
    released_at = stage.clock.now() + _LATE_HOLD
    say(f"{morning.name}: the edition is published")

    if not was_published:
        morning.failures.append("the edition could not be published")

    async def have_canaries() -> bool:
        return len(morning.record.digests()) >= morning.canaries

    await wait_for(morning, have_canaries, what="the canary readers")
    await skip_to(morning, released_at - timedelta(seconds=2))
    await until_done(morning)
    await judge(morning)

    regular = [
        stage.clock.at(line.at)
        for line in morning.record.digests()
        if not morning.due[line.to].is_canary
    ]

    before = sum(at < released_at - timedelta(seconds=1) for at in regular)

    if before:
        morning.failures.append(f"{before} readers got the edition before its release")

    if not regular or min(regular) > released_at + _RELEASE_MARGIN:
        morning.failures.append("the late edition was held for longer than it should")

    others = await morning.connection.fetchval(
        "SELECT count(*) FROM deliveries WHERE created_at >= $1 AND edition_id <> $2",
        to_iso(morning.top - timedelta(hours=1)),
        morning.edition.id,
    )

    if others:
        morning.failures.append(f"{others} digests are from another edition")

    morning.figures["edition"] = {
        "published_minutes_after_the_hour": _LATE.total_seconds() / 60,
        "released_minutes_after_the_hour": round(
            (released_at - morning.top).total_seconds() / 60, 1
        ),
    }


async def _hold(morning: Morning) -> None:
    """Passes when no batch was made while the edition was held, and the objective is
    met after the release."""

    stage = morning.stage
    await start_workers(morning, *_PROVIDER, workers=stage.plan.workers)
    await until_canaries_are_done(morning)
    await skip_to(morning, morning.top - timedelta(seconds=2))
    await until_share(morning, _HOLD_AT)
    environment = {"DATABASE_URL": stage.server.url_of("operator")}

    async def change(action: str) -> None:
        code = await morning.processes.run(
            "admin",
            "edition",
            action,
            "--actor",
            "load test",
            morning.edition.id,
            environment=environment,
        )

        say(f"{morning.name}: aid admin edition {action}")

        if code != 0:
            morning.failures.append(f"`aid admin edition {action}` ended with {code}")

    await change("hold")
    held_at = stage.clock.now()
    accepted = len(morning.record.digests())
    seconds = 20.0 if stage.plan.is_small else 300.0
    await asyncio.sleep(seconds)
    released_at = stage.clock.now()
    accepted_until = len(morning.record.digests())
    await change("release")
    await until_done(morning)
    await judge(morning)

    made = await morning.connection.fetchval(
        "SELECT count(*) FROM send_batches WHERE created_at > $1 AND created_at < $2",
        to_iso(held_at),
        to_iso(released_at),
    )

    if made:
        morning.failures.append(f"{made} batches were made from a held edition")

    if accepted_until >= len(morning.due):
        morning.failures.append("not exercised: every digest was out before the hold")

    morning.figures["hold"] = {
        "seconds": seconds,
        "accepted_before": accepted,
        "accepted_during": accepted_until - accepted,
        "batches_made_during": made,
    }


async def _judge_leavers(morning: Morning, left: Mapping[str, Due]) -> None:
    """The database puts an unsubscribe and a batch with the same reader in an order,
    since both lock the account. After the unsubscribe there may be no batch."""

    rows = await morning.connection.fetch(
        "SELECT u.email, a.created_at AS left_at, b.created_at AS batch_at "
        "FROM audit_log a JOIN users u ON u.id = a.target "
        "LEFT JOIN deliveries d ON d.user_id = u.id AND d.created_at >= $1 "
        "LEFT JOIN send_batches b ON b.id = d.batch_id "
        "WHERE a.action = 'user.unsubscribe' AND a.created_at >= $1",
        to_iso(morning.top - timedelta(hours=1)),
    )

    times = {row["email"]: row for row in rows}
    got = {line.to for line in morning.record.digests()} & left.keys()

    wrong = {
        email
        for email in got
        if email not in times or times[email]["batch_at"] > times[email]["left_at"]
    }

    if unknown := left.keys() - times.keys():
        morning.failures.append(f"{len(unknown)} unsubscribes are not stored")

    if wrong:
        morning.failures.append(
            f"{len(wrong)} got a digest that was put together after they left: "
            f"{load_checks.shown(wrong)}"
        )

    morning.figures["unsubscribed"] = {
        "readers": len(left),
        "with_a_digest_sent_before": len(got),
        "without_a_digest": len(left) - len(got),
    }


async def _web(morning: Morning) -> None:
    """Passes when no request fails, the 95th percentile of each kind is within 200 ms,
    nobody gets a digest that was put together after they left, and nobody who left
    before the hour gets any."""

    stage = morning.stage
    regular = [one.reader for one in morning.due.values() if not one.is_canary]
    stage.chance.shuffle(regular)
    early = regular[: max(5, round(len(regular) * _LEFT_EARLY_SHARE))]
    rest = regular[len(early) :]
    staying = rest[: min(SESSIONS, len(rest) // 2)]
    await write_sessions(morning.connection, staying)
    port = load_processes.free_port()

    traffic = Traffic(
        f"http://127.0.0.1:{port}",
        origin=stage.environments["serve"]["PUBLIC_BASE_URL"],
        secret=stage.environments["serve"]["SECRET_KEYS"],
        leaving=rest[len(staying) :],
        staying=staying,
    )

    await morning.processes.start("serve", port=port)

    if not await load_processes.until_ready(f"http://127.0.0.1:{port}"):
        morning.failures.append("the API is not ready")

    await start_workers(morning, *_PROVIDER, workers=stage.plan.workers)
    await until_canaries_are_done(morning)
    morning.failures.extend(await traffic.unsubscribe(early))
    await skip_to(morning, morning.top - timedelta(seconds=2))
    is_over = asyncio.Event()
    requests = asyncio.create_task(traffic.run(is_over))
    await until_done(morning)
    is_over.set()
    await requests
    early_addresses = {reader.email for reader in early}
    left = {email: morning.due[email] for email in early_addresses | traffic.left}
    await judge(morning, left=left)
    await _judge_leavers(morning, left)
    morning.failures.extend(traffic.failures())
    morning.figures["requests"] = traffic.figures()

    if got := early_addresses & {line.to for line in morning.record.digests()}:
        morning.failures.append(f"{len(got)} got a digest and had left before the hour")

    _judge_account_mail(morning, traffic)


def _judge_account_mail(morning: Morning, traffic: Traffic) -> None:
    received = [
        line.to
        for line in morning.record.lines
        if line.sender.endswith("<account@mail.example.org>")
    ]

    failures = load_checks.judge_receipts(received, owed=(), allowed=traffic.signed_up)
    morning.failures.extend(f"account mail: {failure}" for failure in failures)

    morning.figures["account_mail"] = {
        "asked_for": len(traffic.signed_up),
        "accepted": len(received),
        "limit_per_hour": settings.SIGNUP_MAILS_PER_HOUR,
    }


def _write_scanned_paths(morning: Morning, events: Sequence[str], path: Path) -> None:
    """Of feedback, and one in as many as a digest has to unsubscribe."""

    key = keys.derive(
        morning.stage.environments["serve"]["SECRET_KEYS"], KeyPurpose.LINK
    )

    readers = [one.reader.id for one in morning.due.values()]
    expires_at = datetime.now(UTC) + timedelta(days=7)
    paths: list[str] = []

    for number in range(_SCANNED_PATHS):
        user_id = readers[number % len(readers)]
        signal = _SIGNALS[number % len(_SIGNALS)]
        is_unsubscribe = number % _LINKS_OF_A_DIGEST == 0

        token = (
            links.sign_unsubscribe(key, user_id)
            if is_unsubscribe
            else links.sign_action(
                key,
                FeedbackClaims(
                    user_id=user_id,
                    local_date=morning.top.date(),
                    expires_at=expires_at,
                    signal=signal,
                    event_id=events[number % len(events)],
                ),
            )
        )

        page = "unsubscribe" if is_unsubscribe else "feedback"
        signed = links.with_language(token, ReaderLanguage.EN)
        paths.append(f"/{page}?token={signed}")

    path.write_text("\n".join(paths), "utf-8")


async def _gateway(morning: Morning) -> None:
    """Passes when every link opens and the 95th percentile is within 200 ms."""

    stage = morning.stage

    events = await morning.connection.fetch(
        "SELECT event_id FROM edition_entries WHERE edition_id = $1", morning.edition.id
    )

    paths = stage.plan.folder / morning.name / "paths.txt"
    _write_scanned_paths(morning, [row["event_id"] for row in events], paths)
    ports: list[int] = []

    for number in range(1, _SCANNED_APIS + 1):
        ports.append(load_processes.free_port())
        await morning.processes.start(f"serve-{number}", port=ports[-1])

        if not await load_processes.until_ready(f"http://127.0.0.1:{ports[-1]}"):
            morning.failures.append(f"API {number} is not ready")

    await start_workers(morning, *_PROVIDER, workers=stage.plan.workers)
    await until_canaries_are_done(morning)
    await skip_to(morning, morning.top - timedelta(seconds=2))

    results = [
        await morning.processes.start_scanner(
            number,
            "--paths",
            str(paths),
            "--per-second",
            str(round(_SCANS_PER_SECOND / _SCANNED_APIS, 1)),
            str(port),
        )
        for number, port in enumerate(ports, start=1)
    ]

    await until_done(morning)

    if any(code != 0 for code in await morning.processes.stop_scanners()):
        morning.failures.append("a scanner failed, so the links were not opened")

        return

    await judge(morning)
    figures = [json.loads(result.read_text("utf-8")) for result in results]
    morning.figures["scanners"] = figures

    for number, seen in enumerate(figures, start=1):
        if seen["answers"].keys() != {"200"}:
            morning.failures.append(f"scanner {number} got {seen['answers']}")

        if seen["seconds"].get("p95", math.inf) > P95_SECONDS:
            morning.failures.append(f"scanner {number}: p95 above {P95_SECONDS} s")


async def _play(
    stage: Stage,
    name: str,
    scenario: Scenario,
    *,
    workers: int,
    is_limited: bool = True,
    has_edition: bool = True,
) -> dict[str, object]:
    started = time.monotonic()
    load_before = os.getloadavg()

    morning = await open_morning(
        stage, name, workers=workers, is_limited=is_limited, has_edition=has_edition
    )

    try:
        await scenario(morning)
        morning.failures.extend(await morning.processes.stop())
    finally:
        await morning.processes.kill_all()

    await morning.sampler.stop()
    await morning.connection.close()
    say(f"{name}: {'FAILED' if morning.failures else 'passed'}")

    for failure in morning.failures:
        say(f"{name}: {failure}")

    return {
        "scenario": name,
        "passed": not morning.failures,
        "failures": morning.failures,
        "seconds": round(time.monotonic() - started, 1),
        "workers": workers,
        # Other work on the machine shows here, and in the cores of the whole machine.
        "load_average_before": load_before,
        "load_average_after": os.getloadavg(),
        **morning.figures,
    }


_ONCE: dict[str, Scenario] = {
    "clean": _clean,
    "faults": _faults,
    "late": _late,
    "hold": _hold,
    "web": _web,
    "gateway": _gateway,
}


async def run_scenario(stage: Stage, name: str) -> list[dict[str, object]]:
    if name == "capacity":
        return [
            await _play(
                stage,
                f"capacity-{count}",
                _capacity(count),
                workers=count,
                is_limited=False,
            )
            for count in stage.plan.capacity_workers
        ]

    return [
        await _play(
            stage,
            name,
            _ONCE[name],
            workers=stage.plan.workers,
            has_edition=name != "late",
        )
    ]


SCENARIOS = ("clean", "capacity", "faults", "late", "hold", "web", "gateway")
