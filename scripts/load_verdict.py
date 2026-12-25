"""What every scenario of the load test is judged by, and what is measured in each."""

import json
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import timedelta

from app import settings
from app.timestamps import to_iso
from scripts import load_checks
from scripts import load_processes
from scripts.load_checks import Accepted
from scripts.load_morning import Due
from scripts.load_morning import Morning

_READERS_CHECKED_FOR_REPEATS = 500


_BUILD_LIMIT_SECONDS = 0.05


async def _judge_database(
    morning: Morning, digests: Sequence[Accepted], *, owed: Mapping[str, Due]
) -> None:
    """The service must know what it did: every digest that the provider has is stored
    as sent under the id the provider gave it."""

    rows = await morning.connection.fetch(
        "SELECT u.email, d.state, d.error, d.provider_message_id FROM deliveries d "
        "JOIN users u ON u.id = d.user_id WHERE d.created_at >= $1",
        to_iso(morning.top - timedelta(hours=1)),
    )

    stored = {row["email"]: row for row in rows}
    states: dict[str, int] = {}

    for row in rows:
        name = f"{row['state']} {row['error'] or ''}".strip()
        states[name] = states.get(name, 0) + 1

    morning.figures["deliveries_by_state"] = states

    wrong = {
        line.to
        for line in digests
        if line.to not in stored
        or stored[line.to]["state"] != "sent"
        or stored[line.to]["provider_message_id"] != line.id
    }

    if wrong:
        morning.failures.append(
            f"{len(wrong)} accepted digests are not stored as sent: "
            f"{load_checks.shown(wrong)}"
        )

    unsent = {
        email
        for email in owed
        if email not in stored or stored[email]["state"] != "sent"
    }

    if unsent:
        morning.failures.append(
            f"{len(unsent)} readers have no digest that is stored as sent: "
            f"{load_checks.shown(unsent)}"
        )


async def _judge_repeats(morning: Morning) -> None:
    """Of a part of the readers: no story in the text they had within the lookback. The
    edition has such stories, so the filter had something to hold back."""

    ids = [one.reader.id for one in morning.due.values()]
    chosen = ids[:: max(1, len(ids) // _READERS_CHECKED_FOR_REPEATS)]

    rows = await morning.connection.fetch(
        "SELECT user_id, created_at, placements_json FROM deliveries "
        "WHERE user_id = ANY($1) AND local_date >= $2 AND state = 'sent' "
        "AND placements_json IS NOT NULL",
        chosen,
        (morning.top - timedelta(days=settings.REPEAT_LOOKBACK_DAYS))
        .date()
        .isoformat(),
    )

    had: dict[str, set[tuple[str, str]]] = {}
    today: dict[str, set[tuple[str, str]]] = {}
    since = to_iso(morning.top - timedelta(hours=1))

    for row in rows:
        stories = {
            (str(event_id), str(signature))
            for event_id, signature, *_ in json.loads(row["placements_json"])
        }

        (today if row["created_at"] >= since else had).setdefault(
            row["user_id"], set()
        ).update(stories)

    offered = {(story.event_id, story.signature) for story in morning.edition.stories}
    held_back = sum(len(had.get(id, set()) & offered) for id in today)
    repeated = sum(len(had.get(id, set()) & stories) for id, stories in today.items())
    placed = sum(len(stories) for stories in today.values())

    morning.figures["stories"] = {
        "readers_checked": len(today),
        "per_digest": round(placed / max(1, len(today)), 1),
        "held_back_per_digest": round(held_back / max(1, len(today)), 1),
        "repeated": repeated,
    }

    if repeated > 0:
        morning.failures.append(f"{repeated} stories were sent a second time")

    if held_back == 0:
        morning.failures.append("no reader had received a story of the edition before")


def _note_lateness(
    morning: Morning, digests: Sequence[Accepted], *, owed: Mapping[str, Due]
) -> float:
    clock = morning.stage.clock

    late = {
        line.to: max(
            0.0, (clock.at(line.at) - morning.due[line.to].due_at).total_seconds()
        )
        for line in digests
        if line.to in morning.due
    }

    share = load_checks.on_time_share(
        [seconds for email, seconds in late.items() if email in owed], owed=len(owed)
    )

    morning.figures["lateness"] = {
        "on_time_share": round(share, 5),
        "seconds": load_checks.distribution(list(late.values())),
        "digests": load_checks.by_minutes(list(late.values())),
    }

    return share


def _note_speed(morning: Morning, digests: Sequence[Accepted]) -> None:
    regular = [
        line.at
        for line in digests
        if line.to in morning.due and not morning.due[line.to].is_canary
    ]

    span = load_checks.middle(regular)

    if span is None:
        return

    workers = max(1, len(morning.processes.workers))
    rate = load_checks.rate_in_the_middle(regular)
    log = morning.stage.server.log.read_text("utf-8", errors="replace")

    morning.figures["speed"] = {
        "digests_per_second": round(rate, 2),
        "digests_per_second_and_worker": round(rate / workers, 2),
        "seconds_from_first_to_last": round(
            (max(regular) - min(regular)).total_seconds(), 1
        ),
        "digests_per_batch": round(
            len(digests) / len({line.key for line in digests}), 1
        ),
    }

    # What each digest costs is counted while the workers are at full speed.
    begin, end = span
    morning.figures["machine"] = morning.sampler.figures(begin, end)

    morning.figures["statements"] = load_checks.statements(
        log,
        share=morning.statement_share,
        begin=begin,
        end=end,
        digests=sum(begin < moment <= end for moment in regular),
    )


async def _note_builds(morning: Morning) -> None:
    """From the metrics of the workers, since nothing else sees a single build. The
    percentiles are read between the bounds of the histogram."""

    exposed = [
        await load_processes.read_metrics(service)
        for service in morning.processes.workers
    ]

    buckets: dict[float, float] = {}

    for one in exposed:
        for bound, count in one.builds.items():
            buckets[bound] = buckets.get(bound, 0) + count

    builds = buckets.get(float("inf"), 0)
    slow = load_checks.bucket_quantile(buckets, 0.95)

    if builds == 0 or slow > _BUILD_LIMIT_SECONDS:
        morning.failures.append(
            f"the 95th percentile of a build is {slow * 1000:.0f} ms"
        )

    morning.figures["build"] = {
        "builds": int(builds),
        "mean_ms": round(
            1000 * sum(one.build_seconds for one in exposed) / max(1, builds), 2
        ),
        **{
            f"p{round(share * 100)}_ms": round(
                1000 * load_checks.bucket_quantile(buckets, share), 1
            )
            for share in (0.5, 0.95, 0.99)
        },
        "share_within_50_ms": round(load_checks.share_within(buckets, 0.05), 4),
        "sent_by_worker": [int(one.sent) for one in exposed],
    }


async def judge(
    morning: Morning,
    *,
    left: Mapping[str, Due] | None = None,
) -> None:
    """The conditions of every scenario. `left` are readers who unsubscribed while it
    ran: each may have had the digest or not, which the scenario judges itself."""

    gone = left or {}
    owed = {email: one for email, one in morning.due.items() if email not in gone}
    digests = morning.record.digests()

    morning.failures.extend(
        load_checks.judge_receipts(
            [line.to for line in digests], owed=owed, allowed=gone
        )
    )

    morning.figures["owed"] = len(owed)
    morning.figures["accepted"] = len(digests)
    share = _note_lateness(morning, digests, owed=owed)

    if share < load_checks.ON_TIME_SHARE:
        morning.failures.append(f"only {share:.2%} were in time")

    await _judge_database(morning, digests, owed=owed)
    await _judge_repeats(morning)
    await _note_builds(morning)
    _note_speed(morning, digests)
    morning.figures["provider_requests"] = await morning.processes.outcomes()
