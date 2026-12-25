"""One simulated week of hourly runs, drawn from a profile with a plain seeded
generator.

The state machines in `tests/stateful` are driven by Hypothesis, which builds each run
from earlier ones and steers toward boundaries, so their runs are not independent and
no bound on a failure probability follows from them. Here a week is a function of its
seed alone: `plan.draw_week` draws everything from `random.Random(seed)`, and this
module carries the plan out on a fresh `World` through the real `run_pipeline`. Weeks
with different seeds are independent and identically distributed by construction.

After every hour the stored state is checked against invariants I1 to I6 and the
day-level requirements. What each check allows after a fault is written at the check;
no exception is wider than the ones `tests/stateful/test_delivery_machine.py` and
the limitations in `README.md` already document."""

import asyncio
import hashlib
import html
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qsl
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

from app import settings
from app.adapters.llm import LlmError
from app.context import Context
from app.models import RunStatus
from app.models import SourceItem
from app.pipeline import feedback_token
from app.pipeline import run
from app.pipeline.run import RunOutcome
from app.repositories._common import to_iso
from app.result import is_error
from app.sources._common import FetchError
from tests.fakes import llm as scripted
from tests.fakes.adapters import make_item
from tests.fakes.api import api_client
from tests.fakes.database import InjectedFault
from tests.fakes.database import ProcessKilled
from tests.fakes.world import World
from tests.fakes.world import build_world
from tests.instrumentation import invariants
from tests.instrumentation.recorder import TransitionRecorder
from tests.models import delivery
from tests.simulation import observe
from tests.simulation import plan as plans
from tests.simulation.observe import ObservingDatabase
from tests.simulation.plan import Click
from tests.simulation.plan import HourPlan
from tests.simulation.plan import WeekPlan
from tests.simulation.profile import BASE
from tests.simulation.profile import FaultProfile

MISSED = "missed"
CRASHED = "crashed"
CANCELLED = "cancelled"
KILLED = "killed"
RAISED = "raised"
LEASE_REFUSED = "another run is in progress"

_RECORD_SEND = "UPDATE digests SET delivery_status"
_QUIZ_LINK = re.compile(r'href="([^"]*/quiz\?[^"]*)"')
_PAGE_TITLE = re.compile(r"<h1>(.*?)</h1>")
_PAGES_OF_A_VALID_LINK = {"Thanks, noted", "Already done"}
_SIGNALS = {"more": "more_like_this", "less": "less_like_this"}
_RETRYING = (delivery.DUE, delivery.FAILED_1, delivery.FAILED_2)
# An item counts as something to send for this long after it arrived. The service
# looks back 72 hours from when it first stored the item, which is later.
_FRESH_HOURS = 48
_KEPT_TABLES = (
    "runs",
    "source_runs",
    "digests",
    "digest_events",
    "sources",
    "feedback",
    "quiz_answers",
    "preferences",
)


@dataclass(frozen=True, slots=True)
class Violation:
    """`seed` and `hour` replay it: `simulate_week(seed, profile)` breaks the rule
    at that hour again."""

    seed: int
    hour: int
    rule: str
    detail: str


@dataclass(frozen=True, slots=True)
class WeekResult:
    seed: int
    timezone: str
    delivery_hour: int
    start: str
    # Hours in which the scheduler started a run, and how each run ended. An hour
    # with two runs at once counts both.
    hours_run: int
    outcomes: dict[str, int]
    # Faults in the plan, and those of them a run met. A refused email in an hour
    # whose run the schedule skips is drawn and not met.
    faults_drawn: dict[str, int]
    faults_met: dict[str, int]
    links_followed: dict[str, int]
    digests_sent: int
    digests_delivered: int
    # Local days that lie whole inside the week, and those of them on which no
    # digest reached the owner, by reason.
    days: int
    days_without_digest: dict[str, int]
    failed_runs: int
    # Digests the provider accepted and the service never recorded as sent before
    # their day ended: the one documented exception to "no item reaches the owner
    # twice".
    deliveries_unknown: int
    violations: tuple[Violation, ...]
    # Steps of M1 or M2 the models do not have. Not part of the oracle.
    model_disagreements: tuple[str, ...]
    transitions: dict[str, int]
    pairs: dict[str, int]
    # A hash of what the week left: the emails and the tables that outlive a run.
    fingerprint: str

    @property
    def clean(self) -> bool:
        return len(self.violations) == 0


@dataclass(frozen=True, slots=True)
class _Before:
    """What is read just before the scheduler starts a run."""

    state: str
    attempts: int
    delivered: int
    live_lease: bool
    something_to_send: bool


@dataclass(frozen=True, slots=True)
class _Arrival:
    story: str
    hour: int


class _FaultyModel:
    """Makes the scripted model fail by position: the n-th call of a run, or every
    call during an outage."""

    __slots__ = ("_calls", "_faults", "_outage", "met")

    def __init__(self, llm: scripted.ScriptedLlm) -> None:
        self._calls = 0
        self._faults: dict[int, str] = {}
        self._outage = False
        self.met: Counter[str] = Counter()

        defaults: dict[str, scripted.Handler] = {
            scripted.SCORE_SHEET: scripted.score_every_event(),
            scripted.PLAN: scripted.always({}),
            scripted.SUMMARY: scripted.always(
                {"title": "A scripted headline", "summary": "Someone did something."}
            ),
            scripted.VERDICT: scripted.always({}),
        }

        for schema_name, handler in defaults.items():
            llm.on(schema_name, self._wrapped(handler))

    def _wrapped(self, handler: scripted.Handler) -> scripted.Handler:
        def reply(user: str) -> scripted.Reply:
            self._calls += 1

            if self._outage:
                return LlmError.NETWORK

            match self._faults.get(self._calls):
                case plans.LLM_INVALID:
                    self.met["llm_reply_invalid"] += 1

                    return LlmError.INVALID_RESPONSE
                case plans.LLM_ERROR:
                    self.met["llm_call_error"] += 1

                    return LlmError.NETWORK
                case _:
                    return handler(user)

        return reply

    @property
    def calls(self) -> int:
        """Calls since the last `arm`."""

        return self._calls

    def arm(self, hour: HourPlan) -> None:
        self._calls = 0
        self._faults = dict(hour.llm_call_faults)
        self._outage = hour.llm_outage

    def disarm(self) -> None:
        self._faults = {}
        self._outage = False


class _Simulation:
    """Carries one plan out. One instance, one week."""

    def __init__(
        self,
        plan: WeekPlan,
        world: World,
        database: ObservingDatabase,
        recorder: TransitionRecorder,
        client: httpx.AsyncClient,
    ) -> None:
        self.plan = plan
        self.world = world
        self.database = database
        self.recorder = recorder
        self.client = client
        self.zone = ZoneInfo(plan.timezone)
        self.model = _FaultyModel(world.llm)

        self.feeds: dict[str, list[SourceItem]] = {
            source: [] for source in plan.sources
        }

        self.arrivals: dict[str, _Arrival] = {}
        self.outcomes: Counter[str] = Counter()
        self.drawn: Counter[str] = Counter()
        self.met: Counter[str] = Counter()
        self.links: Counter[str] = Counter()
        self.violations: list[Violation] = []
        self.hours_run = 0
        self.killed_runs: set[str] = set()
        self.model_faults_before = 0
        self.delivery_state = delivery.MODEL.initial
        self.local_date = self._local(plan.start).date()

    def _local(self, moment: datetime) -> datetime:
        return moment.astimezone(self.zone)

    def _now(self) -> datetime:
        return self.world.clock.now()

    def _day_start(self) -> datetime:
        return self._local(self._now()).replace(
            hour=0, minute=0, second=0, microsecond=0
        )

    def _violated(self, hour: HourPlan, rule: str, details: list[str]) -> None:
        self.violations.extend(
            Violation(seed=self.plan.seed, hour=hour.index, rule=rule, detail=detail)
            for detail in details
        )

    async def _count(self, sql: str, params: tuple[object, ...] = ()) -> int:
        row = await self.world.database.fetch_one(sql, params)

        return 0 if row is None else int(str(next(iter(row.values()))))

    async def _failed_since(self, day_start: datetime) -> int:
        """Counted with a statement of its own. The service's check of I5
        (`verify.too_many_attempts`) counts through `RunRepository`, which is the
        code a run uses to decide whether to try again, so an oracle built on it
        would agree with a wrong count."""

        return await self._count(
            "SELECT COUNT(*) FROM runs WHERE started_at >= ? "
            "AND outcome IN ('failed', 'crashed', 'abandoned')",
            (to_iso(day_start),),
        )

    async def _too_many_attempts(self) -> list[str]:
        failures = await self._failed_since(self._day_start())

        if failures > settings.MAX_DAILY_DELIVERY_ATTEMPTS:
            return [f"I5: {failures} failed runs today"]

        return []

    async def _delivery_state(self) -> str:
        """The state of model M3, read from the tables and the clock as
        `DeliveryDriver.state` reads it, in the time zone of this week."""

        local = self._local(self._now())

        sent_today = await self._count(
            "SELECT COUNT(*) FROM digests WHERE delivery_status = 'sent' AND date = ?",
            (local.date().isoformat(),),
        )

        if sent_today > 0:
            return delivery.SENT

        if local.hour < self.plan.delivery_hour:
            return delivery.NOT_DUE

        day_start = self._day_start()
        failures = await self._failed_since(day_start)

        failures += await self._count(
            "SELECT COUNT(*) FROM runs WHERE finished_at IS NULL AND started_at >= ?",
            (to_iso(day_start),),
        )

        if failures >= settings.MAX_DAILY_DELIVERY_ATTEMPTS:
            return delivery.EXHAUSTED

        return _RETRYING[failures]

    # The clock, the news and the owner.

    async def _clock_moved(self) -> None:
        """Reports the steps of M3 that the passing of time makes."""

        model = delivery.MODEL
        state = await self._delivery_state()
        today = self._local(self._now()).date()
        reached = self.delivery_state
        steps = []

        if today != self.local_date:
            steps.append(model.step(reached, delivery.NEXT_DAY))
            reached = delivery.NOT_DUE

        if reached == delivery.NOT_DUE and state == delivery.DUE:
            steps.append(model.step(reached, delivery.REACH_HOUR))
            reached = delivery.DUE

        if reached != state:
            self.recorder.start(model.name)
            steps = []

        for step in steps:
            self.recorder.record(model.name, step)

        self.delivery_state = state
        self.local_date = today

    def _arrive(self, hour: HourPlan) -> None:
        for new in hour.new_items:
            item = make_item(
                new.source,
                new.slug,
                story=new.story,
                published_at=self._now() - timedelta(minutes=10),
            )

            self.feeds[new.source].insert(0, item)
            self.arrivals[item.id] = _Arrival(story=new.story, hour=hour.index)

    async def _link(self, click: Click, digest_id: str) -> tuple[str, dict[str, str]]:
        """The path and fields of the link the owner follows; no fields when the
        digest has no such link."""

        world = self.world

        if click.kind == "quiz":
            sent = next(
                message
                for message in world.email.delivered
                if message.idempotency_key == digest_id
            )

            links = _QUIZ_LINK.findall(sent.html)

            if not links:
                return ("/quiz", {})

            chosen = html.unescape(links[int(click.pick * len(links))])

            return ("/quiz", dict(parse_qsl(urlsplit(chosen).query)))

        digest = await world.ctx.digests.find_by_id(digest_id)
        assert not is_error(digest)
        expires_at = digest.created_at + timedelta(days=settings.FEEDBACK_TOKEN_DAYS)
        fields = {"signal": "mute_source"}

        if click.kind == "mute":
            fields["source"] = self.plan.sources[
                int(click.pick * len(self.plan.sources))
            ]
        else:
            placements = await world.ctx.digests.list_placements(digest_id)

            fields = {
                "signal": _SIGNALS[click.kind],
                "event": placements[int(click.pick * len(placements))].event_id,
            }

        fields["token"] = feedback_token.sign(
            settings.FEEDBACK_SECRET,
            digest_id=digest_id,
            expires_at=expires_at,
            scope=feedback_token.feedback_scope(
                fields["signal"], fields.get("event"), fields.get("source"), None
            ),
        )

        return ("/feedback", fields)

    async def _follow_link(self, hour: HourPlan, click: Click) -> None:
        """The owner opens one link of the newest digest in the inbox and presses
        its button (FR7.2). Inside a week no link has expired, so the answer is the
        confirmation or "already done"."""

        delivered = self.world.email.delivered_keys

        if not delivered:
            return

        path, fields = await self._link(click, delivered[-1])

        if not fields:
            return

        opened = await self.client.get(path, params=fields)
        pressed = await self.client.post(path, data=fields)
        title = _PAGE_TITLE.search(pressed.text)
        page = "" if title is None else title.group(1)
        self.links[click.kind] += 1

        if opened.status_code != 200 or page not in _PAGES_OF_A_VALID_LINK:
            self._violated(
                hour,
                "FR7.2",
                [f"the {click.kind} link answered {pressed.status_code} {page!r}"],
            )

    # One run.

    async def _something_to_send(self, hour: HourPlan, today: str) -> bool:
        """Whether a run with nothing failing would have a digest to send. This is
        worked out from what the simulation fed in, not from the service's own
        selection: an undelivered digest of today, or an item in a feed that can be
        read this hour whose story is in no sent digest."""

        world = self.world

        waiting = await self._count(
            "SELECT COUNT(*) FROM digests WHERE delivery_status != 'sent' AND date = ?",
            (today,),
        )

        if waiting > 0:
            return True

        rows = await world.database.fetch_all(
            "SELECT DISTINCT listed.value AS item_id FROM digest_events de "
            "JOIN digests d ON d.id = de.digest_id, "
            "json_each(de.item_ids_json) AS listed WHERE d.delivery_status = 'sent'"
        )

        sent_stories = {self.arrivals[str(row["item_id"])].story for row in rows}
        blocked = set((await world.ctx.preferences.interests()).blocked_sources)
        failing = {source for source, _fault in hour.source_faults}

        readable = [
            source.id
            for source in await world.ctx.sources.list_enabled()
            if source.id not in blocked | failing
        ]

        return any(
            self.arrivals[item.id].story not in sent_stories
            and hour.index - self.arrivals[item.id].hour <= _FRESH_HOURS
            for source in readable
            for item in self.feeds.get(source, [])[: self.plan.feed_length]
        )

    async def _look(self, hour: HourPlan) -> _Before:
        world = self.world
        state = self.delivery_state
        live = await invariants.live_lease(world.ctx, self._now())
        today = self._local(self._now()).date().isoformat()

        return _Before(
            state=state,
            attempts=len(world.email.attempts),
            delivered=len(world.email.delivered),
            live_lease=len(live) > 0,
            something_to_send=state in _RETRYING
            and await self._something_to_send(hour, today),
        )

    def _arm(self, hour: HourPlan) -> None:
        """Puts the faults of the plan in the way of the run about to start."""

        world = self.world

        for source in self.plan.sources:
            world.adapter.give(source, self.feeds[source][: self.plan.feed_length])

        for source, fault in hour.source_faults:
            match fault:
                case plans.SOURCE_ERROR:
                    world.adapter.fail(source, FetchError.RATE_LIMITED)
                case plans.SOURCE_RAISES:
                    world.adapter.explode(source)
                case _:
                    # NOTE: The fake's `hang` sleeps in real time. A deadline that
                    # ran out reaches the service as `TimeoutError`, so that is
                    # raised here at once.
                    world.adapter.explode(source, TimeoutError())

        if hour.email == plans.EMAIL_REFUSED:
            world.email.fail_next()
        elif hour.email == plans.EMAIL_REPLY_LOST:
            world.email.lose_reply()

        self.model.arm(hour)

        if hour.write_fails_at is not None:
            world.database.fail_at(hour.write_fails_at)

        if hour.write_cancelled_at is not None:
            world.database.cancel_at(hour.write_cancelled_at)

        if hour.write_killed_at is not None:
            world.database.kill_at(hour.write_killed_at)

    def _count_drawn(self, hour: HourPlan) -> None:
        drawn = self.drawn
        drawn["hour_missed"] += hour.missed
        drawn["runs_overlap"] += hour.overlap
        drawn["email_refused"] += hour.email == plans.EMAIL_REFUSED
        drawn["email_reply_lost"] += hour.email == plans.EMAIL_REPLY_LOST
        drawn["llm_outage"] += hour.llm_outage
        drawn["write_fails"] += hour.write_fails_at is not None
        drawn["write_cancelled"] += hour.write_cancelled_at is not None
        drawn["write_killed"] += hour.write_killed_at is not None

        for _source, fault in hour.source_faults:
            drawn[f"source_{fault}"] += 1

        for _position, fault in hour.llm_call_faults:
            drawn[
                "llm_reply_invalid" if fault == plans.LLM_INVALID else "llm_call_error"
            ] += 1

    def _count_met(
        self, hour: HourPlan, before: _Before, writes: int, fetched: int
    ) -> None:
        met = self.met
        met["runs_overlap"] += hour.overlap
        met["llm_outage"] += hour.llm_outage and self.model.calls > 0

        if len(self.world.email.attempts) > before.attempts:
            met["email_refused"] += hour.email == plans.EMAIL_REFUSED
            met["email_reply_lost"] += hour.email == plans.EMAIL_REPLY_LOST

        if fetched > 0:
            for _source, fault in hour.source_faults:
                met[f"source_{fault}"] += 1

        for name, position in (
            ("write_fails", hour.write_fails_at),
            ("write_cancelled", hour.write_cancelled_at),
            ("write_killed", hour.write_killed_at),
        ):
            met[name] += position is not None and position <= writes

    @staticmethod
    def _label(result: RunOutcome | BaseException) -> str:
        match result:
            case RunOutcome(status=RunStatus.SKIPPED):
                return f"skipped: {result.reason}"
            case RunOutcome():
                return str(result.status)
            case InjectedFault():
                return CRASHED
            case asyncio.CancelledError():
                return CANCELLED
            case ProcessKilled():
                return KILLED
            case _:
                return RAISED

    async def _run(self, hour: HourPlan) -> tuple[_Before, list[str], bool]:
        """Starts the hour's run, or two at once, and returns what was read before
        it, how each run ended, and whether a fault stopped a database write."""

        world = self.world
        before = await self._look(hour)
        run_ids = [f"run-{hour.index:03d}"]

        if hour.overlap:
            run_ids.append(f"run-{hour.index:03d}-second")

        self._arm(hour)
        writes = world.database.writes
        injected = world.database.injected
        fetched = len(world.adapter.fetched)
        interrupted = len(self.database.interrupted)

        results = await asyncio.gather(
            *(
                run.run_pipeline(
                    world.ctx,
                    adapters={world.adapter.kind: world.adapter},
                    force=False,
                    dry_run=False,
                    run_id=run_id,
                )
                for run_id in run_ids
            ),
            return_exceptions=True,
        )

        self._count_met(
            hour,
            before,
            world.database.writes - writes,
            len(world.adapter.fetched) - fetched,
        )

        world.database.revive()
        world.email.recover()
        self.model.disarm()
        labels = [self._label(result) for result in results]
        self.hours_run += 1
        self.outcomes.update(labels)

        self.killed_runs.update(
            run_id
            for run_id, label in zip(run_ids, labels, strict=True)
            if label == KILLED
        )

        self._violated(
            hour,
            "run",
            [
                f"{run_id} raised {result!r}"
                for run_id, result, label in zip(run_ids, results, labels, strict=True)
                if label == RAISED
            ],
        )

        faulted = world.database.injected > injected
        stopped = self.database.interrupted[interrupted:]
        await self._delivery_step(hour, before, labels, stopped)

        return (before, labels, faulted)

    async def _delivery_step(
        self,
        hour: HourPlan,
        before: _Before,
        labels: list[str],
        stopped: list[tuple[str, tuple[object, ...]]],
    ) -> None:
        """Reports the run as a step of M3 when it is one: a run with the provider
        refusing, a run killed between the send and its record, or a plain run, and
        the service moved as the model says. Anything else starts a new walk."""

        model = delivery.MODEL
        reached = await self._delivery_state()
        event = delivery.RUN_OK
        output = labels[0].split(":")[0]

        if hour.email == plans.EMAIL_REFUSED:
            event = delivery.RUN_EMAIL_FAILS
        elif labels[0] == KILLED and stopped[0][0].startswith(_RECORD_SEND):
            event = delivery.KILL_AFTER_SEND

        step = model.step(before.state, event)
        self.delivery_state = reached

        if hour.overlap or step.target != reached or step.output != output:
            self.recorder.start(model.name)

            return

        self.recorder.record(model.name, step)

    # The checks.

    async def _unknown_deliveries(self) -> set[str]:
        """Digests the provider accepted that are not recorded as sent and whose day
        is over. The service cannot tell them from digests that never went out, so
        the next day's digest may repeat their items (`README.md`, Limitations).
        A digest of today is not in this set: the next run sends it again under the
        same key."""

        today = self._local(self._now()).date().isoformat()

        rows = await self.world.database.fetch_all(
            "SELECT id FROM digests WHERE delivery_status != 'sent' AND date < ?",
            (today,),
        )

        return {str(row["id"]) for row in rows} & set(self.world.email.delivered_keys)

    async def _items_in_two_inbox_digests(self) -> list[str]:
        """`invariants.items_delivered_twice` without the digests of
        `_unknown_deliveries`. The state machine drops the whole check once one such
        digest exists; here only that digest is left out."""

        known = sorted(
            set(self.world.email.delivered_keys) - await self._unknown_deliveries()
        )

        if len(known) < 2:
            return []

        marks = ",".join("?" * len(known))

        rows = await self.world.database.fetch_all(
            "SELECT listed.value AS item_id, COUNT(DISTINCT de.digest_id) AS digests "
            "FROM digest_events de, json_each(de.item_ids_json) AS listed "
            f"WHERE de.digest_id IN ({marks}) GROUP BY listed.value "
            "HAVING COUNT(DISTINCT de.digest_id) > 1",
            tuple(known),
        )

        return [
            f"item {row['item_id']} reached the owner in {row['digests']} digests"
            for row in rows
        ]

    async def _leases_left(self, hour: HourPlan, *, faulted: bool) -> list[str]:
        """I3 (S1). A lease may be left only by a run that could not free it: its
        `DELETE` was stopped by a fault or by the death of the process. Such a lease
        runs out after 90 minutes, and the first run after that takes it, so a
        lease that has run out must not outlive an hour whose run met no fault."""

        could_not_free = {
            str(params[1])
            for sql, params in self.database.interrupted
            if sql.startswith(observe.RELEASE)
        }

        rows = await self.world.database.fetch_all(
            "SELECT holder, expires_at FROM run_lease"
        )

        problems = [
            f"lease still held by {row['holder']}, which freed it or never ran"
            for row in rows
            if str(row["holder"]) not in could_not_free
        ]

        problems.extend(
            f"the lease of {row['holder']} ran out and a run left it in place"
            for row in rows
            if not hour.missed
            and not faulted
            and str(row["expires_at"]) < to_iso(self._now())
        )

        return problems

    async def _runs_left_open(self, labels: list[str], *, faulted: bool) -> list[str]:
        """I4. A run record may be left open only by a run that was killed or whose
        closing write was stopped, and the next run that holds the lease closes
        it."""

        could_not_close = self.killed_runs | {
            str(params[-1])
            for sql, params in self.database.interrupted
            if sql.startswith(observe.FINISH)
        }

        rows = await self.world.database.fetch_all(
            "SELECT id FROM runs WHERE finished_at IS NULL"
        )

        open_runs = [str(row["id"]) for row in rows]

        problems = [
            f"run {run_id} has no end and nothing stopped it from closing"
            for run_id in open_runs
            if run_id not in could_not_close
        ]

        held_the_lease = any(not label.endswith(LEASE_REFUSED) for label in labels)

        if len(open_runs) > 1:
            problems.append(f"{len(open_runs)} runs have no end")

        if open_runs and held_the_lease and not faulted:
            problems.append(f"a run held the lease and left {open_runs} open")

        return problems

    async def _one_digest_a_day(self) -> list[str]:
        """FR7.1: no local day has two digests recorded as sent, and none has two
        in the inbox."""

        world = self.world

        rows = await world.database.fetch_all(
            "SELECT date, COUNT(*) AS digests FROM digests "
            "WHERE delivery_status = 'sent' GROUP BY date HAVING COUNT(*) > 1"
        )

        problems = [f"{row['digests']} digests sent for {row['date']}" for row in rows]
        delivered = set(world.email.delivered_keys)

        dates = Counter(
            str(row["date"])
            for row in await world.database.fetch_all("SELECT id, date FROM digests")
            if str(row["id"]) in delivered
        )

        problems.extend(
            f"{count} digests in the inbox for {date}"
            for date, count in dates.items()
            if count > 1
        )

        return problems

    async def _sent_when_due(
        self, hour: HourPlan, before: _Before, labels: list[str], *, faulted: bool
    ) -> list[str]:
        """FR7.1 for one run. Outside the hours in which a digest is due no send is
        tried, whatever fails. When one is due, there is something to send and
        nothing fails, the run sends it; failing sources are not an excuse
        (FR1.5)."""

        world = self.world
        problems: list[str] = []
        tried = len(world.email.attempts) - before.attempts

        if before.state not in _RETRYING and tried > 0:
            problems.append(f"a send was tried in state {before.state}")

        today = self._local(self._now()).date().isoformat()
        rows = await world.database.fetch_all("SELECT id, date FROM digests")
        dates = {str(row["id"]): str(row["date"]) for row in rows}

        problems.extend(
            f"digest {key} for {dates[key]} reached the owner on {today}"
            for key in world.email.delivered_keys[before.delivered :]
            if dates[key] != today
        )

        nothing_failed = (
            not faulted
            and not hour.overlap
            and hour.email == plans.EMAIL_OK
            and not before.live_lease
            and not (hour.llm_outage and self.model.calls > 0)
            and sum(self.model.met.values()) == self.model_faults_before
        )

        if (
            before.state in _RETRYING
            and before.something_to_send
            and nothing_failed
            and labels != [str(RunStatus.SENT)]
        ):
            problems.append(f"a digest was due and the run ended {labels[0]!r}")

        return problems

    async def _check(
        self,
        hour: HourPlan,
        before: _Before | None,
        labels: list[str],
        *,
        faulted: bool,
    ) -> None:
        world = self.world
        database = world.database

        checks = {
            "I1": await invariants.sent_without_email(database, world.email),
            "I2": await invariants.items_sent_twice(world.ctx),
            "I2 inbox": await self._items_in_two_inbox_digests(),
            "I3": await self._leases_left(hour, faulted=faulted),
            "I4": await self._runs_left_open(labels, faulted=faulted),
            "I5": await self._too_many_attempts(),
            "I6": await invariants.weights_out_of_range(world.ctx),
            "FR7.1 one a day": await self._one_digest_a_day(),
        }

        if before is not None:
            checks["FR7.1 when due"] = await self._sent_when_due(
                hour, before, labels, faulted=faulted
            )

        for rule, problems in checks.items():
            self._violated(hour, rule, problems)

    async def hour(self, hour: HourPlan) -> None:
        self.world.clock.set(
            self.plan.start + timedelta(hours=hour.index, seconds=hour.jitter_seconds)
        )

        await self._clock_moved()
        self._arrive(hour)
        self._count_drawn(hour)

        if hour.click is not None:
            await self._follow_link(hour, hour.click)

        if hour.missed:
            self.outcomes[MISSED] += 1
            self.met["hour_missed"] += 1
            await self._check(hour, None, [], faulted=False)

            return

        self.model_faults_before = sum(self.model.met.values())
        before, labels, faulted = await self._run(hour)
        await self._check(hour, before, labels, faulted=faulted)

    # The end of the week.

    async def _days_without_digest(self) -> tuple[int, Counter[str]]:
        """Counts the local days that lie whole inside the week and sorts those with
        no digest in the inbox by reason: no run started from the delivery hour on,
        three runs failed, every run found nothing new, or anything else."""

        world = self.world
        plan = self.plan
        end = plan.start + timedelta(hours=len(plan.hours))
        delivered = set(world.email.delivered_keys)
        rows = await world.database.fetch_all("SELECT id, date FROM digests")
        with_digest = {str(row["date"]) for row in rows if str(row["id"]) in delivered}
        runs_from_the_hour: Counter[str] = Counter()

        for hour in plan.hours:
            local = self._local(plan.start + timedelta(hours=hour.index))

            if not hour.missed and local.hour >= plan.delivery_hour:
                runs_from_the_hour[local.date().isoformat()] += 1

        days = 0
        without: Counter[str] = Counter()
        first = self._local(plan.start).date()

        for offset in range(len(plan.hours) // 24):
            day = first + timedelta(days=offset)
            day_start = datetime(day.year, day.month, day.day, tzinfo=self.zone)
            next_day = day + timedelta(days=1)

            day_end = datetime(
                next_day.year, next_day.month, next_day.day, tzinfo=self.zone
            )

            if day_end > end:
                continue

            days += 1

            if day.isoformat() in with_digest:
                continue

            recorded = await world.database.fetch_all(
                "SELECT outcome FROM runs WHERE started_at >= ? AND started_at < ?",
                (to_iso(day_start), to_iso(day_end)),
            )

            ended = Counter(str(row["outcome"]) for row in recorded)
            failed = ended["failed"] + ended["crashed"] + ended["abandoned"]

            if runs_from_the_hour[day.isoformat()] == 0:
                without["no run from the delivery hour on"] += 1
            elif failed >= settings.MAX_DAILY_DELIVERY_ATTEMPTS:
                without["three failed runs"] += 1
            elif recorded and set(ended) == {"skipped"}:
                without["nothing new to send"] += 1
            else:
                without["other"] += 1

        return (days, without)

    async def _fingerprint(self) -> str:
        world = self.world

        kept = {
            "emails": [
                [message.idempotency_key, message.subject, message.html]
                for message in world.email.delivered
            ],
            "attempts": len(world.email.attempts),
            "tables": await invariants.snapshot(world.database, _KEPT_TABLES),
        }

        return hashlib.sha256(
            json.dumps(kept, sort_keys=True, default=str).encode()
        ).hexdigest()

    async def result(self) -> WeekResult:
        world = self.world
        plan = self.plan
        days, without = await self._days_without_digest()

        transitions = {
            f"{model} :: {label}": count
            for (model, label), count in sorted(self.recorder.transitions.items())
        }

        pairs = {
            f"{model} :: {first} :: {second}": count
            for (model, first, second), count in sorted(self.recorder.pairs.items())
        }

        return WeekResult(
            seed=plan.seed,
            timezone=plan.timezone,
            delivery_hour=plan.delivery_hour,
            start=plan.start.isoformat(),
            hours_run=self.hours_run,
            outcomes=dict(sorted(self.outcomes.items())),
            faults_drawn=dict(sorted((+self.drawn).items())),
            faults_met=dict(sorted((+self.met + self.model.met).items())),
            links_followed=dict(sorted(self.links.items())),
            digests_sent=await self._count(
                "SELECT COUNT(*) FROM digests WHERE delivery_status = 'sent'"
            ),
            digests_delivered=len(world.email.delivered),
            days=days,
            days_without_digest=dict(sorted(without.items())),
            failed_runs=await self._count(
                "SELECT COUNT(*) FROM runs "
                "WHERE outcome IN ('failed', 'crashed', 'abandoned')"
            ),
            deliveries_unknown=len(await self._unknown_deliveries()),
            violations=tuple(self.violations),
            model_disagreements=tuple(self.database.disagreements),
            transitions=transitions,
            pairs=pairs,
            fingerprint=await self._fingerprint(),
        )


async def run_plan(plan: WeekPlan, *, keep_database: Path | None = None) -> WeekResult:
    """Carries a plan out on a fresh world. `keep_database` names a file the
    database is copied to at the end, for `scripts/profile_from_db.py`."""

    world = await build_world(start=plan.start, sources=plan.sources)
    recorder = TransitionRecorder()
    database = ObservingDatabase(world.database, world.clock, recorder)

    world.ctx = Context(
        http=world.http,
        llm=world.llm,
        embeddings=world.embeddings,
        browser=None,
        email=world.email,
        clock=world.clock,
        database=database,
        ids=world.ids,
        adapters=world.adapters,
    )

    profile = await world.ctx.preferences.profile()

    await world.ctx.preferences.save_profile(
        profile.model_copy(
            update={"timezone": plan.timezone, "delivery_hour": plan.delivery_hour}
        ),
        now=plan.start,
    )

    recorder.start(delivery.MODEL.name)

    # Leaving the client closes the context and with it the database.
    async with api_client(world) as client:
        simulation = _Simulation(plan, world, database, recorder, client)

        for hour in plan.hours:
            await simulation.hour(hour)

        if keep_database is not None:
            await world.database.backup(keep_database)

        return await simulation.result()


async def simulate_week(
    seed: int,
    profile: FaultProfile = BASE,
    *,
    days: int = 7,
    keep_database: Path | None = None,
) -> WeekResult:
    """One week drawn from `profile` with `random.Random(seed)` and carried out.
    Nothing else is random: no Hypothesis, no global generator, no wall clock."""

    return await run_plan(
        plans.draw_week(seed, profile, days=days), keep_database=keep_database
    )
