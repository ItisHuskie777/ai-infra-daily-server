"""One driver per model: it turns a model event into calls on the real service and
reads the model state back from the database. The transition tests and the state
machines both go through these, so the model has one meaning."""

import argparse
from datetime import datetime
from datetime import timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

import httpx

from app import cli
from app import settings
from app.models import DeliveryStatus
from app.models import Digest
from app.models import DigestStyle
from app.models import Event
from app.models import Feedback
from app.models import FeedbackSignal
from app.models import Interests
from app.models import Profile
from app.models import QuizQuestion
from app.models import RunStatus
from app.models import SourceItem
from app.models import Topic
from app.pipeline import cluster
from app.pipeline import embed
from app.pipeline import feedback
from app.pipeline import feedback_token
from app.pipeline import quiz
from app.pipeline.run import RunOutcome
from app.repositories._common import to_iso
from app.result import is_error
from tests.fakes.adapters import make_item
from tests.fakes.database import ProcessKilled
from tests.fakes.world import World
from tests.instrumentation import invariants
from tests.models import delivery
from tests.models import item
from tests.models import ladders
from tests.models import lease
from tests.models import link
from tests.models import run_record
from tests.models import source
from tests.models.base import Model


class Driver(Protocol):
    model: Model

    async def state(self) -> str: ...

    async def apply(self, event: str) -> str | None: ...

    async def unchanged(self, event: str) -> object:
        """What must be equal before and after a step that stays in its state; None
        when the event is allowed to leave traces (a skipped run still fetches)."""


_LEASE_HOLDERS = {
    lease.ACQUIRE_A: "run-a",
    lease.ACQUIRE_B: "run-b",
    lease.RELEASE_A: "run-a",
    lease.RELEASE_B: "run-b",
}
_RUN_OUTPUTS = {
    RunStatus.SENT: delivery.OUT_SENT,
    RunStatus.FAILED: delivery.OUT_FAILED,
    RunStatus.SKIPPED: delivery.OUT_SKIPPED,
    RunStatus.DRY_RUN: delivery.OUT_DRY_RUN,
}
_LINK_PAGES = {
    "Confirm": link.PAGE_CONFIRM,
    "Thanks, noted": link.PAGE_DONE,
    "Already done": link.PAGE_ALREADY,
    "Invalid link": link.PAGE_INVALID,
    "Link expired": link.PAGE_EXPIRED,
}


class LeaseDriver:
    model = lease.MODEL

    def __init__(self, world: World) -> None:
        self._world = world
        self._duration = timedelta(minutes=settings.RUN_LEASE_MINUTES)

    async def state(self) -> str:
        row = await self._world.database.fetch_one(
            "SELECT holder, expires_at FROM run_lease"
        )

        if row is None:
            return lease.FREE

        expired = str(row["expires_at"]) < to_iso(self._world.clock.now())
        letter = "a" if row["holder"] == "run-a" else "b"

        return f"expired_{letter}" if expired else f"live_{letter}"

    async def apply(self, event: str) -> str | None:
        runs = self._world.ctx.runs

        if event == lease.EXPIRE:
            self._world.clock.advance(self._duration + timedelta(minutes=1))

            return None

        holder = _LEASE_HOLDERS[event]

        if event in {lease.RELEASE_A, lease.RELEASE_B}:
            await runs.release_lease(holder)

            return None

        granted = await runs.acquire_lease(
            holder, now=self._world.clock.now(), duration=self._duration
        )

        return lease.GRANTED if granted else lease.REFUSED

    async def unchanged(self, event: str) -> object:
        return await invariants.snapshot(self._world.database, ("run_lease",))


class RunRecordDriver:
    model = run_record.MODEL
    _RUN_ID = "run-under-test"

    def __init__(self, world: World) -> None:
        self._world = world
        self._stage = 0

    async def state(self) -> str:
        row = await self._world.database.fetch_one(
            "SELECT finished_at, outcome FROM runs WHERE id = ?", (self._RUN_ID,)
        )

        if row is None:
            return run_record.ABSENT

        if row["finished_at"] is None:
            return run_record.RUNNING

        return str(row["outcome"])

    async def stage(self) -> str | None:
        row = await self._world.database.fetch_one(
            "SELECT stage FROM runs WHERE id = ?", (self._RUN_ID,)
        )

        return None if row is None else str(row["stage"])

    async def apply(self, event: str) -> str | None:
        runs = self._world.ctx.runs
        now = self._world.clock.now()

        if event == run_record.START:
            await runs.start(self._RUN_ID, now=now)
        elif event == run_record.ADVANCE:
            stage = run_record.STAGES[self._stage % len(run_record.STAGES)]
            self._stage += 1
            await runs.set_stage(self._RUN_ID, stage)

            return stage
        elif event == run_record.ABANDON:
            await runs.abandon_unfinished(except_id="a-later-run", now=now)
        elif event == run_record.PRUNE:
            await runs.prune_before(now + timedelta(days=1))
        else:
            await runs.finish(
                self._RUN_ID,
                now=now,
                outcome=RunStatus(run_record.FINISH_EVENTS[event]),
                detail=None,
                digest_id=None,
            )

        return None

    async def unchanged(self, event: str) -> object:
        # Entering a stage rewrites the stage column and leaves the state as it is.
        if event == run_record.ADVANCE:
            return None

        return await invariants.snapshot(self._world.database, ("runs",))


class DeliveryDriver:
    """Drives whole pipeline runs through one local day and the next. The profile is
    the one in `tests/test.env`: Europe/London, delivery hour 8."""

    model = delivery.MODEL
    _SOURCE = "alpha"
    _RECORD_SEND = "UPDATE digests SET delivery_status"

    def __init__(self, world: World) -> None:
        self._world = world
        self.last_outcome: RunOutcome | None = None

    async def prepare(self) -> None:
        """Two hours before the delivery hour of the first day."""

        self._world.clock.set(self._local_day_start() + timedelta(hours=6))

    def _local_now(self) -> datetime:
        return self._world.clock.now().astimezone(ZoneInfo(settings.TIMEZONE))

    def _local_day_start(self) -> datetime:
        return self._local_now().replace(hour=0, minute=0, second=0, microsecond=0)

    async def state(self) -> str:
        """Read from the tables and the clock. It does not ask the service's own
        schedule function, which is the code these tests check."""

        local = self._local_now()

        sent_today = await self._world.database.fetch_one(
            "SELECT COUNT(*) AS digests FROM digests WHERE delivery_status = 'sent' "
            "AND date = ?",
            (local.date().isoformat(),),
        )

        if sent_today is not None and int(str(sent_today["digests"])) > 0:
            return delivery.SENT

        profile = await self._world.ctx.preferences.profile()

        if local.hour < profile.delivery_hour:
            return delivery.NOT_DUE

        day_start = self._local_day_start()
        failures = await invariants.failed_runs_since(self._world.ctx, day_start)

        open_runs = await self._world.database.fetch_one(
            "SELECT COUNT(*) AS runs FROM runs WHERE finished_at IS NULL "
            "AND started_at >= ?",
            (to_iso(day_start),),
        )

        failures += 0 if open_runs is None else int(str(open_runs["runs"]))

        if failures >= settings.MAX_DAILY_DELIVERY_ATTEMPTS:
            return delivery.EXHAUSTED

        return (delivery.DUE, delivery.FAILED_1, delivery.FAILED_2)[failures]

    async def _run(self, *, force: bool = False, dry_run: bool = False) -> str:
        self._world.new_items(self._SOURCE, 2)
        outcome = await self._world.run(force=force, dry_run=dry_run)
        self.last_outcome = outcome

        return _RUN_OUTPUTS[outcome.status]

    async def apply(self, event: str) -> str | None:  # noqa: PLR0911
        world = self._world
        world.email.recover()

        match event:
            case delivery.REACH_HOUR:
                due_at = self._local_day_start() + timedelta(
                    hours=settings.DELIVERY_HOUR
                )

                world.clock.set(max(world.clock.now(), due_at))

                return None
            case delivery.NEXT_DAY:
                world.clock.set(self._local_day_start() + timedelta(days=1, hours=6))

                return None
            case delivery.RUN_OK:
                return await self._run()
            case delivery.FORCE_OK:
                return await self._run(force=True)
            case delivery.DRY_RUN:
                return await self._run(dry_run=True)
            case delivery.RUN_EMAIL_FAILS:
                world.email.fail_next()
                output = await self._run()
                world.email.recover()

                return output
            case _:
                return await self._killed_after_send()

    async def _killed_after_send(self) -> str:
        world = self._world
        world.database.kill_on(self._RECORD_SEND)

        try:
            output = await self._run()
        except ProcessKilled:
            # The dead run still holds the lease; the next run can start once it has
            # run out.
            world.database.revive()
            world.clock.advance(timedelta(minutes=settings.RUN_LEASE_MINUTES + 1))

            return delivery.OUT_KILLED

        world.database.revive()

        return output

    async def unchanged(self, event: str) -> object:
        # A forced run on a day that already has its digest sends a second one.
        if event == delivery.FORCE_OK:
            return None

        return {
            "digests": await invariants.snapshot(
                self._world.database, ("digests", "digest_events")
            ),
            "inbox": list(self._world.email.delivered_keys),
        }


class LinkDriver:
    """One quiz link ("the digest was too short") or one feedback link ("more like
    this") from a digest that was really built and sent, followed through the API."""

    model = link.MODEL
    _KEPT = ("feedback", "quiz_answers", "preferences", "sources", "threads")

    def __init__(self, world: World, client: httpx.AsyncClient, kind: str) -> None:
        self._world = world
        self._client = client
        self._kind = kind
        self._path = "/quiz" if kind == "quiz" else "/feedback"
        self._fields: dict[str, str] = {}
        self._other: dict[str, str] = {}
        self._expires_at = world.clock.now()
        self.digest_id = ""

    async def prepare(self) -> None:
        world = self._world
        world.new_items("alpha", 2)
        outcome = await world.run(force=True)
        assert outcome.digest_id is not None
        self.digest_id = outcome.digest_id

        self._expires_at = world.clock.now() + timedelta(
            days=settings.FEEDBACK_TOKEN_DAYS
        )

        if self._kind == "quiz":
            scope = feedback_token.quiz_scope("length", "more")
            self._fields = {"question": "length", "answer": "more"}
            self._other = {"question": "length", "answer": "less"}
        else:
            placement = (await world.ctx.digests.list_placements(self.digest_id))[0]
            signal = FeedbackSignal.MORE_LIKE_THIS.value

            scope = feedback_token.feedback_scope(
                signal, placement.event_id, None, None
            )

            self._fields = {"signal": signal, "event": placement.event_id}

            self._other = {
                "signal": FeedbackSignal.LESS_LIKE_THIS.value,
                "event": placement.event_id,
            }

        self._fields["token"] = feedback_token.sign(
            settings.FEEDBACK_SECRET,
            digest_id=self.digest_id,
            expires_at=self._expires_at,
            scope=scope,
        )

    async def state(self) -> str:
        table = "quiz_answers" if self._kind == "quiz" else "feedback"

        row = await self._world.database.fetch_one(
            f"SELECT COUNT(*) AS used FROM {table} WHERE digest_id = ?",
            (self.digest_id,),
        )

        applied = row is not None and int(str(row["used"])) > 0
        expired = self._world.clock.now() >= self._expires_at.replace(microsecond=0)

        if applied:
            return link.APPLIED_EXPIRED if expired else link.APPLIED

        return link.EXPIRED if expired else link.FRESH

    def _altered_token(self) -> str:
        body, signature = self._fields["token"].split(".")
        swapped = "A" if signature[0] != "A" else "B"

        return f"{body}.{swapped}{signature[1:]}"

    async def apply(self, event: str) -> str | None:
        if event == link.EXPIRE:
            self._world.clock.advance(timedelta(days=settings.FEEDBACK_TOKEN_DAYS + 1))

            return None

        if event == link.GET:
            response = await self._client.get(self._path, params=self._fields)
        elif event == link.POST_VALID:
            response = await self._client.post(self._path, data=self._fields)
        elif event == link.POST_ALTERED:
            response = await self._client.post(
                self._path, data={**self._fields, "token": self._altered_token()}
            )
        else:
            response = await self._client.post(
                self._path, data={**self._other, "token": self._fields["token"]}
            )

        title = response.text.split("<h1>")[1].split("</h1>")[0]

        return _LINK_PAGES[title]

    async def unchanged(self, event: str) -> object:
        return await invariants.snapshot(self._world.database, self._KEPT)


class ItemDriver:
    model = item.MODEL

    def __init__(self, world: World) -> None:
        self._world = world

        self._item: SourceItem = make_item(
            "alpha",
            "the-item",
            story="the-item",
            published_at=world.clock.now() - timedelta(hours=1),
        )

    async def state(self) -> str:
        row = await self._world.database.fetch_one(
            "SELECT text, event_id, embedding IS NULL AS unembedded, "
            "length(embedding) AS size FROM items WHERE id = ?",
            (self._item.id,),
        )

        if row is None:
            return item.ABSENT

        if row["text"] == "" and not row["unembedded"] and row["size"] == 0:
            return item.PRUNED

        if row["event_id"] is not None:
            return item.CLUSTERED

        return item.NEW if row["unembedded"] else item.EMBEDDED

    async def apply(self, event: str) -> str | None:
        ctx = self._world.ctx

        if event == item.INSERT:
            await ctx.items.insert_new([self._item], first_seen_at=ctx.clock.now())
        elif event == item.EMBED:
            await embed.embed_pending_items(ctx)
        elif event == item.CLUSTER:
            await cluster.cluster_recent_items(ctx)
        else:
            await ctx.items.prune_before(ctx.clock.now())

        return None

    async def unchanged(self, event: str) -> object:
        return await invariants.snapshot(self._world.database, ("items", "events"))


class SourceDriver:
    """Each "more", "less" and "mute" arrives from a different digest, as it would
    from the emails of different days, so no link is a repeat of an earlier one."""

    model = source.MODEL

    def __init__(self, world: World, source_id: str = "alpha") -> None:
        self._world = world
        self.source_id = source_id
        self._count = 0

    async def state(self) -> str:
        found = await self._world.ctx.sources.find_by_id(self.source_id)
        assert not is_error(found)
        interests = await self._world.ctx.preferences.interests()
        blocked = self.source_id in interests.blocked_sources

        if found.enabled:
            return source.BLOCKED_ENABLED if blocked else source.ACTIVE

        return source.MUTED if blocked else source.DISABLED

    async def weight(self) -> float:
        found = await self._world.ctx.sources.find_by_id(self.source_id)
        assert not is_error(found)

        return found.weight

    async def _digest(self) -> str:
        """An empty digest for the feedback to refer to."""

        self._count += 1
        digest_id = f"digest-{self.source_id}-{self._count}"

        await self._world.ctx.digests.save(
            Digest(
                id=digest_id,
                date="2026-11-02",
                style=DigestStyle.BALANCED,
                subject="A digest",
                html="",
                health=(),
                delivery_status=DeliveryStatus.SENT,
                delivery_error=None,
                created_at=self._world.clock.now(),
            ),
            [],
        )

        return digest_id

    async def _event(self) -> str:
        """An event with one item of the source."""

        ctx = self._world.ctx
        now = ctx.clock.now()

        reported = make_item(
            self.source_id, f"feedback-{self._count}", published_at=now
        )

        await ctx.items.insert_new([reported], first_seen_at=now)
        event_id = cluster.event_id_for(reported.id)

        await ctx.events.create(
            Event(
                id=event_id,
                thread_id=None,
                title=reported.title,
                created_at=now,
                updated_at=now,
                centroid_item_id=reported.id,
            )
        )

        await ctx.items.assign_event([reported.id], event_id)

        return event_id

    async def _feedback(self, signal: FeedbackSignal) -> None:
        ctx = self._world.ctx
        digest_id = await self._digest()
        on_source = signal is FeedbackSignal.MUTE_SOURCE

        received = Feedback(
            created_at=ctx.clock.now(),
            digest_id=digest_id,
            event_id=None if on_source else await self._event(),
            item_id=None,
            source_id=self.source_id if on_source else None,
            signal=signal,
        )

        outcome = await feedback.apply_feedback(
            ctx, received, await ctx.preferences.interests()
        )

        assert not is_error(outcome)
        await ctx.preferences.save_interests(outcome.interests, now=ctx.clock.now())

    async def _edit_blocked(self, action: str) -> None:
        """What `aid prefs block` and `aid prefs unblock` do."""

        ctx = self._world.ctx

        edited = cli._edit_interests(
            await ctx.preferences.interests(),
            argparse.Namespace(action=action, value=self.source_id, exclude=False),
        )

        await ctx.preferences.save_interests(edited, now=ctx.clock.now())

    async def apply(self, event: str) -> str | None:
        ctx = self._world.ctx
        now = ctx.clock.now()

        match event:
            case source.MORE:
                await self._feedback(FeedbackSignal.MORE_LIKE_THIS)
            case source.LESS:
                await self._feedback(FeedbackSignal.LESS_LIKE_THIS)
            case source.MUTE:
                await self._feedback(FeedbackSignal.MUTE_SOURCE)
            case source.ENABLE:
                await ctx.sources.set_enabled(self.source_id, enabled=True, now=now)
            case source.DISABLE:
                await ctx.sources.set_enabled(self.source_id, enabled=False, now=now)
            case source.BLOCK | source.UNBLOCK:
                await self._edit_blocked(event)
            case _:
                found = await ctx.sources.find_by_id(self.source_id)
                assert not is_error(found)

                await ctx.sources.seed(
                    [found.model_copy(update={"enabled": True, "weight": 1.0})],
                    now=now,
                )

        return None

    async def unchanged(self, event: str) -> object:
        if event in {source.MORE, source.LESS}:
            return None

        found = await self._world.ctx.sources.find_by_id(self.source_id)
        assert not is_error(found)

        return (found.enabled, found.weight)


class LadderDriver:
    """The quiz ladders are pure functions of the profile and the interests, so this
    driver keeps both in memory and needs no database."""

    def __init__(self, model: Model) -> None:
        self.model = model

        self._profile = Profile(
            email="owner@example.org",
            timezone="Europe/London",
            delivery_hour=8,
            digest_style=DigestStyle.BALANCED,
        )

        self._interests = Interests()

    async def state(self) -> str:
        if self.model is ladders.STYLE:
            return self._profile.digest_style.value

        if self.model is ladders.DEPTH:
            return self._interests.technical_depth.value

        return f"{self._interests.topic_weights.get(Topic.MODELS, 1.0):.1f}"

    async def apply(self, event: str) -> str | None:
        if self.model is ladders.TOPIC_WEIGHT:
            question = (
                QuizQuestion.TOPICS
                if event == ladders.MORE
                else QuizQuestion.FEWER_TOPICS
            )

            answer = Topic.MODELS.value
        else:
            question = (
                QuizQuestion.LENGTH
                if self.model is ladders.STYLE
                else QuizQuestion.DEPTH
            )

            answer = event

        outcome = quiz.resolve_answer(question, answer, self._profile, self._interests)
        assert not is_error(outcome)
        self._profile = outcome.profile
        self._interests = outcome.interests

        return None

    async def unchanged(self, event: str) -> object:
        return (self._profile, self._interests)
