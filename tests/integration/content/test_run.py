import asyncio
import json
from datetime import datetime
from datetime import timedelta

import pytest

from app import settings
from app.adapters.llm import LlmError
from app.content_figures import ContentOutcome
from app.edition_signals import EntrySignals
from app.models import ItemKind
from app.pipeline.embed import build_embedding_text
from app.repositories.system_flags import SystemFlag
from app.repositories.system_flags import SystemFlagRepository
from tests.fakes import rows
from tests.fakes.content_world import FULL_EDITION
from tests.fakes.content_world import GROUPS
from tests.fakes.content_world import ContentWorld
from tests.fakes.content_world import numbers_of
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import unit
from tests.fakes.llm import _EVENT_ID
from tests.fakes.llm import SCORE_SHEET
from tests.fakes.llm import SUMMARY
from tests.fakes.llm import Reply
from tests.fakes.stores import OpenDatabase
from tests.instrumentation import logs


async def _user_with_interests(world: ContentWorld, *, keyword: str) -> None:
    interests = json.dumps({"include_keywords": [keyword]})

    await world.database.execute(
        "INSERT INTO users (id, email, status, timezone, delivery_hour, "
        "digest_style, interests_json, jitter_slot, created_at, updated_at) "
        "VALUES ('user-4711', 'reader@example.org', 'active', 'UTC', 8, 'balanced', "
        "?, 0, app_now(), app_now())",
        (interests,),
    )

    await world.database.execute(
        "INSERT INTO pool_keywords (keyword, users) VALUES (?, 7)", (keyword,)
    )


async def _earlier_editions(world: ContentWorld, *, items: int) -> None:
    """Three, each four times the size of the one that the run will make."""

    for number in range(3):
        await rows.add(
            world.database,
            "editions",
            id=f"earlier-{number}",
            state="published",
            entry_count=FULL_EDITION * 4,
            stats_json=json.dumps({"items": items}),
        )


class TestPublish:
    async def test_an_edition_is_published_with_its_entries(
        self, content: ContentWorld
    ) -> None:
        result = await content.run()

        assert result.figures.outcome is ContentOutcome.PUBLISHED
        assert await content.editions() == [(result.edition_id, "published")]
        rows = await content.rows("SELECT * FROM edition_entries ORDER BY rank")
        assert [row["rank"] for row in rows] == list(range(1, FULL_EDITION + 1))

        assert {row["section"] for row in rows} == {
            "models",
            "policy",
            "agents",
            "business",
        }

        assert all("A scripted headline" in str(row["view_json"]) for row in rows)
        assert all("example.org" in str(row["view_json"]) for row in rows)

    async def test_the_signals_of_an_entry_hold_what_delivery_reads(
        self, content: ContentWorld
    ) -> None:
        await content.run()

        rows = await content.rows("SELECT * FROM edition_entries WHERE rank = 1")
        signals = EntrySignals.model_validate_json(str(rows[0]["signals_json"]))
        assert signals.relevance == pytest.approx(0.7)
        assert signals.source_weights == {"alpha": 1.0}
        assert signals.lead_source_id == "alpha"
        assert signals.keywords_text.startswith(" a scripted headline ")
        assert list(signals.item_kinds) == json.loads(str(rows[0]["item_ids_json"]))

    async def test_all_but_canary_readers_wait_for_the_hold(
        self, content: ContentWorld
    ) -> None:
        await content.run()

        row = (await content.rows("SELECT * FROM editions"))[0]
        hold = content_time(row["released_at"]) - content_time(row["published_at"])

        assert hold.total_seconds() == pytest.approx(
            settings.CANARY_HOLD_MINUTES * 60, abs=1
        )

    async def test_while_publishing_is_paused_nothing_is_published(
        self, content: ContentWorld
    ) -> None:
        flags = SystemFlagRepository(content.database)
        await flags.change(SystemFlag.PUBLISH_PAUSED, is_set=True, actor="ops")

        paused = await content.run()

        assert paused.figures.outcome is ContentOutcome.PAUSED
        assert await content.editions() == [(paused.edition_id, "draft")]

        await flags.change(SystemFlag.PUBLISH_PAUSED, is_set=False, actor="ops")
        resumed = await content.run()

        assert await content.editions() == [(resumed.edition_id, "published")]

    async def test_a_dry_run_writes_no_edition(self, content: ContentWorld) -> None:
        result = await content.run(dry_run=True)

        assert result.figures.outcome is ContentOutcome.DRY_RUN
        assert result.figures.entries == FULL_EDITION
        assert await content.editions() == []

    async def test_the_figures_of_the_run_are_stored(
        self, content: ContentWorld
    ) -> None:
        def reply(_: str) -> Reply:
            content.tokens.prompt += 100
            content.tokens.completion += 10

            return {"title": "A headline", "summary": "Something happened."}

        content.llm.on(SUMMARY, reply)

        result = await content.run()

        detail = await content.detail_of(result.run_id)
        assert detail["outcome"] == "published"

        assert detail["llm_tokens"] == {
            "prompt": 100 * FULL_EDITION,
            "completion": 10 * FULL_EDITION,
        }

        calls = detail["llm_calls"]
        assert isinstance(calls, dict)
        assert calls["summarise"] == {"ok": FULL_EDITION}
        seconds = detail["stage_seconds"]
        assert isinstance(seconds, dict)
        assert next(iter(seconds)) == "seed"
        assert list(seconds)[-1] == "publish"
        assert detail["summaries_written"] == FULL_EDITION
        rows = await content.rows("SELECT outcome, edition_id FROM runs")
        assert rows == [{"outcome": "published", "edition_id": result.edition_id}]
        usage = await content.rows("SELECT tokens FROM llm_usage")
        assert usage == [{"tokens": 110 * FULL_EDITION}]


def content_time(value: object) -> datetime:
    return datetime.fromisoformat(str(value))


class TestSummaries:
    async def test_an_unchanged_event_is_not_summarised_twice(
        self, content: ContentWorld
    ) -> None:
        await content.run()
        content.llm.calls.clear()

        again = await content.run()

        assert again.figures.outcome is ContentOutcome.PUBLISHED
        assert content.llm.calls_for(SUMMARY) == []
        assert again.figures.summaries_reused == FULL_EDITION

    async def test_one_more_comment_keeps_the_text_and_a_report_renews_it(
        self, content: ContentWorld
    ) -> None:
        content.publish_items(story="big")
        await content.run()
        content.llm.calls.clear()
        content.publish_items(story="big", kind=ItemKind.DISCUSSION)

        await content.run()

        assert content.llm.calls_for(SUMMARY) == []

        content.publish_items(story="big", kind=ItemKind.PRIMARY)

        await content.run()

        assert len(content.llm.calls_for(SUMMARY)) == 1

    async def test_a_run_stopped_by_its_deadline_keeps_its_texts_for_the_next(
        self, content: ContentWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        deadline = asyncio.timeout(None)

        def reply(_: str) -> Reply:
            if len(content.llm.calls_for(SUMMARY)) == FULL_EDITION // 2:
                deadline.reschedule(0)

            return {"title": "A headline", "summary": "Something happened."}

        content.llm.on(SUMMARY, reply)

        stopped = await content.run(deadline=deadline)

        assert stopped.figures.outcome is ContentOutcome.DEADLINE
        assert await content.editions() == []
        ended = logs.interface_record(caplog, "The content run published nothing.")
        assert ended == {"outcome": "deadline", "reasons": ()}
        kept = len(await content.rows("SELECT event_id FROM event_summaries"))
        assert 0 < kept < FULL_EDITION
        content.llm.calls.clear()
        content.llm.on(SUMMARY, lambda _: {"title": "A headline", "summary": "Text."})

        following = await content.run()

        assert following.figures.outcome is ContentOutcome.PUBLISHED
        assert len(content.llm.calls_for(SUMMARY)) == FULL_EDITION - kept
        assert content.llm.calls_for(SCORE_SHEET) == []

    async def test_addresses_in_the_text_of_the_model_reach_no_reader(
        self, content: ContentWorld
    ) -> None:
        content.llm.on(
            SUMMARY,
            lambda _: {
                "title": "Log in at evil.example now",
                "summary": "See https://evil.example/login or evil.example.",
            },
        )

        await content.run()

        rows = await content.rows("SELECT view_json FROM edition_entries")

        assert "evil.example" not in json.dumps(rows)

    async def test_a_text_of_nothing_but_addresses_is_a_failed_summary(
        self, content: ContentWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        content.llm.on(
            SUMMARY, lambda _: {"title": "https://evil.example/x", "summary": "Text."}
        )

        result = await content.run()

        assert result.figures.outcome is ContentOutcome.GATED
        assert result.figures.summaries_failed == FULL_EDITION
        found = logs.interface_records(caplog, "A summary held nothing but addresses.")
        assert len(found) == FULL_EDITION


class TestReview:
    async def test_entries_of_one_story_become_one(self, content: ContentWorld) -> None:
        # Too far apart for the clustering, and near enough for one story.
        for title, vector in (("Tale one", unit(0)), ("Tale two", planted(0.69))):
            for item in content.publish_items(title=title):
                content.embeddings.plant(build_embedding_text(item), vector)

        content.llm.on(GROUPS, lambda user: {"same_story": [numbers_of(user, "Tale")]})

        result = await content.run()

        assert result.figures.entries == FULL_EDITION + 1
        assert len(content.llm.calls_for(GROUPS)) == 1

    async def test_a_failed_review_leaves_the_pool_as_it_is(
        self, content: ContentWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        content.llm.fail(GROUPS)

        result = await content.run()

        assert result.figures.outcome is ContentOutcome.PUBLISHED

        assert logs.interface_record(
            caplog, "Stories were not merged; the pool stays as it is."
        ) == {"error": LlmError.NETWORK, "entries": FULL_EDITION}


class TestGate:
    async def test_a_gated_edition_leaves_the_previous_one_current(
        self, content: ContentWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        good = await content.run()
        monkeypatch.setattr(settings, "EDITION_MIN_ENTRIES", FULL_EDITION + 1)

        bad = await content.run()

        assert bad.figures.outcome is ContentOutcome.GATED
        assert bad.figures.reasons == ("too_few_entries",)

        assert dict(await content.editions()) == {
            good.edition_id: "published",
            bad.edition_id: "gated",
        }

    @pytest.mark.parametrize(
        ("items", "outcome"),
        [
            # A quarter of the usual news, and a quarter of the usual edition.
            (FULL_EDITION * 4, ContentOutcome.PUBLISHED),
            # As much news as ever, of which the run lost three quarters.
            (FULL_EDITION, ContentOutcome.GATED),
        ],
    )
    async def test_a_quiet_week_is_told_from_a_broken_run(
        self,
        items: int,
        outcome: ContentOutcome,
        content: ContentWorld,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        await _earlier_editions(content, items=items)

        result = await content.run()

        said = logs.interface_records(
            caplog, "The edition is small because there was little news."
        )

        assert result.figures.outcome is outcome

        assert said == (
            [{"entries": FULL_EDITION, "items": FULL_EDITION}]
            if outcome is ContentOutcome.PUBLISHED
            else []
        )

    async def test_most_sources_failing_stops_a_small_edition(
        self, content: ContentWorld
    ) -> None:
        await _earlier_editions(content, items=FULL_EDITION * 4)

        for name in ("beta", "gamma"):
            await content.add_source(name)
            content.adapter.fail(name)

        result = await content.run()

        assert result.figures.reasons == ("far_below_median",)

    async def test_a_total_model_outage_publishes_nothing(
        self, content: ContentWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        good = await content.run()
        await content.database.execute("DELETE FROM event_summaries")
        content.publish_items(FULL_EDITION)
        content.llm.fail_everything()

        result = await content.run()

        assert result.figures.outcome is ContentOutcome.GATED
        assert "too_many_failed_summaries" in result.figures.reasons
        assert (good.edition_id, "published") in await content.editions()
        assert (result.edition_id, "gated") in await content.editions()

        refused = logs.interface_records(
            caplog, "The rest of a stage goes without the model."
        )

        assert refused[-1] == {"stage": "summarise", "reason": "network"}

    async def test_past_the_tokens_of_the_day_no_call_is_made(
        self, content: ContentWorld
    ) -> None:
        today = content.clock.now().date().isoformat()

        await content.database.execute(
            "INSERT INTO llm_usage (day, tokens) VALUES (?, ?)",
            (today, settings.LLM_DAILY_TOKEN_BUDGET),
        )

        result = await content.run()

        assert result.figures.outcome is ContentOutcome.GATED
        assert content.llm.calls == []
        assert set(result.figures.llm_calls["score"]) == {"budget_spent"}


class TestRepeats:
    async def test_a_twin_of_a_story_of_an_earlier_edition_is_marked(
        self, content: ContentWorld
    ) -> None:
        """Too far apart to be one event and too close to be two stories."""

        await content.add_source("beta")
        (first,) = content.publish_items(title="First report", story="one")
        content.embeddings.plant(build_embedding_text(first), unit(0))
        await content.run()
        content.clock.advance(timedelta(hours=1))

        (second,) = content.publish_items(
            title="Second report", story="two", source_id="beta"
        )

        content.embeddings.plant(build_embedding_text(second), planted(0.69))

        result = await content.run()

        assert result.figures.outcome is ContentOutcome.PUBLISHED

        found = await content.rows(
            "SELECT a.title AS a, b.title AS b FROM edition_pairs p "
            "JOIN events a ON a.id = p.event_a JOIN events b ON b.id = p.event_b "
            "WHERE p.relation = 'repeat'"
        )

        assert [{row["a"], row["b"]} for row in found] == [{first.title, second.title}]


class TestReaders:
    async def test_no_prompt_holds_anything_of_a_reader(
        self, content: ContentWorld
    ) -> None:
        await _user_with_interests(content, keyword="quokka farming")

        await content.run()

        prompts = " ".join(f"{call.system} {call.user}" for call in content.llm.calls)
        assert settings.EDITORIAL_BRIEF in prompts
        assert "quokka" not in prompts.lower()
        assert "user-4711" not in prompts
        assert "reader@example.org" not in prompts

    async def test_a_keyword_of_readers_brings_in_what_the_score_leaves_out(
        self, content: ContentWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        def scores(user: str) -> Reply:
            low = {
                line.split(":")[0].removeprefix("Event ")
                for line in user.splitlines()
                if line.startswith("Event ") and "niche" in line.lower()
            }

            return {
                "scores": [
                    {
                        "event_id": event_id,
                        "relevance": 0.0 if event_id in low else 0.7,
                        "rationale": "scripted",
                        "topics": [("models", "policy", "agents")[position % 3]],
                    }
                    for position, event_id in enumerate(_EVENT_ID.findall(user))
                ]
            }

        content.llm.on(SCORE_SHEET, scores)
        content.publish_items(title="A niche report on quokka farming")

        without = await content.run()
        await _user_with_interests(content, keyword="quokka farming")
        with_keyword = await content.run()

        assert without.figures.entries == FULL_EDITION
        assert with_keyword.figures.entries == FULL_EDITION + 1
        assert "quokka" not in caplog.text


class TestEnd:
    async def test_two_runs_at_once_give_one_edition(
        self, content: ContentWorld, open_store: OpenDatabase
    ) -> None:
        other = ContentWorld(open_store, name="second")
        content.llm.is_pausing = True

        async with asyncio.TaskGroup() as group:
            first = group.create_task(content.run())
            await content.llm.reached.wait()
            second = await other.run()
            content.llm.resume.set()

        await other.close()

        assert second.figures.outcome is ContentOutcome.LEASE_HELD
        assert first.result().figures.outcome is ContentOutcome.PUBLISHED
        assert len(await content.editions()) == 1
        rows = await content.rows("SELECT outcome FROM runs ORDER BY outcome")
        assert [row["outcome"] for row in rows] == ["published", "skipped"]

    async def test_a_run_that_was_killed_is_closed_by_the_next(
        self, content: ContentWorld
    ) -> None:
        await content.ctx.runs.start("killed")

        await content.database.execute(
            "INSERT INTO editions (id, run_id, state, created_at) "
            "VALUES ('left', 'killed', 'draft', app_now())"
        )

        result = await content.run()

        assert await content.editions() == [(result.edition_id, "published")]
        rows = await content.rows("SELECT outcome FROM runs WHERE id = 'killed'")
        assert rows == [{"outcome": "abandoned"}]

    async def test_a_crash_is_recorded_and_gives_the_lease_back(
        self,
        content: ContentWorld,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        async def broken(_: object) -> None:
            raise RuntimeError("scripted")

        with monkeypatch.context() as patch:
            patch.setattr("app.pipeline.embed.embed_pending_items", broken)
            crashed = await content.run()

        assert crashed.figures.outcome is ContentOutcome.CRASHED
        assert crashed.figures.reasons == ("RuntimeError('scripted')",)
        assert logs.interface_record(caplog, "The content run crashed.") == {}
        detail = await content.detail_of(crashed.run_id)
        assert detail["outcome"] == "crashed"
        following = await content.run()
        assert following.figures.outcome is ContentOutcome.PUBLISHED

    async def test_a_cancelled_run_says_so_and_gives_the_lease_back(
        self, content: ContentWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        content.llm.is_pausing = True
        running = asyncio.create_task(content.run())
        await content.llm.reached.wait()

        running.cancel()

        with pytest.raises(asyncio.CancelledError):
            await running

        assert logs.interface_record(caplog, "The content run was cancelled.") == {}
        rows = await content.rows("SELECT outcome FROM runs")
        assert rows == [{"outcome": "cancelled"}]
        content.llm.is_pausing = False
        following = await content.run()
        assert following.figures.outcome is ContentOutcome.PUBLISHED

    async def test_a_blocked_domain_has_no_entry(
        self, content: ContentWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await content.add_source("beta")
        content.publish_items(source_id="beta")
        monkeypatch.setattr(settings, "LINK_DOMAIN_BLOCKLIST", ("beta.example.org",))

        result = await content.run()

        assert result.figures.entries == FULL_EDITION
        rows = await content.rows("SELECT view_json FROM edition_entries")
        assert "beta.example.org" not in json.dumps(rows)
