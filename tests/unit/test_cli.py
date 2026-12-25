"""Category partition over the commands of `aid`, run against the service over fakes.

Each command is a function of a context and parsed arguments, so the tests parse a
real command line, call the command with the fake context and check the exit code,
the printed text and the stored state. The parser is tested at the edges of its
choices.
"""

import argparse
import asyncio
import os
import signal
from collections.abc import Sequence
from datetime import timedelta

import pytest

from app import cli
from app import context
from app.context import AbstractContext
from app.models import DigestStyle
from app.models import Interests
from app.models import RunStatus
from app.models import TechnicalDepth
from app.sources import registry
from tests.fakes.world import World
from tests.fakes.world import build_world


def parse(*words: str) -> argparse.Namespace:
    return cli._build_parser().parse_args(list(words))


async def aid(world: World, *words: str) -> int:
    args = parse(*words)

    return await cli._COMMANDS[args.command](world.ctx, args)


class TestParser:
    def test_every_command_has_a_function(self) -> None:
        parser = cli._build_parser()

        (commands,) = [
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        ]

        assert set(commands.choices) == {
            *cli._COMMANDS,
            *cli._VERSION_4_COMMANDS,
            "config",
        }

    @pytest.mark.parametrize(
        "words",
        [
            [],
            ["unknown"],
            ["stage", "rank"],
            ["sources"],
            ["sources", "weight", "alpha", "heavy"],
            ["prefs", "set-hour", "-1"],
            ["prefs", "set-hour", "24"],
            ["prefs", "set-style", "long"],
            ["prefs", "set-depth", "shallow"],
            ["threads"],
            ["threads", "pin"],
            ["digests"],
            ["runs"],
            ["prefs"],
        ],
    )
    def test_a_bad_command_line_exits_with_status_2(
        self, words: Sequence[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as stopped:
            cli._build_parser().parse_args(list(words))

        assert stopped.value.code == 2

    @pytest.mark.parametrize("hour", ["0", "23"])
    def test_the_first_and_last_hour_are_accepted(self, hour: str) -> None:
        assert parse("prefs", "set-hour", hour).value == int(hour)

    def test_run_flags_default_to_off(self) -> None:
        plain = parse("run")
        both = parse("run", "--force", "--dry-run")

        assert (plain.force, plain.dry_run) == (False, False)
        assert (both.force, both.dry_run) == (True, True)


class TestSources:
    async def test_list_prints_one_line_per_source_with_state_and_weight(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await world.ctx.sources.set_enabled(
            "beta", enabled=False, now=world.clock.now()
        )

        assert await aid(world, "sources", "list") == 0

        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == len(await world.ctx.sources.list_all())
        assert f"on  1.00 {'alpha':<28} {'rss':<12} Source alpha" in lines
        assert f"off 1.00 {'beta':<28} {'rss':<12} Source beta" in lines

    async def test_disable_then_enable_changes_the_source(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert await aid(world, "sources", "disable", "alpha") == 0
        disabled = await world.ctx.sources.find_by_id("alpha")
        assert await aid(world, "sources", "enable", "alpha") == 0
        enabled = await world.ctx.sources.find_by_id("alpha")

        assert (disabled.enabled, enabled.enabled) == (False, True)
        assert capsys.readouterr().out == "source alpha updated\n" * 2

    @pytest.mark.requirement("FR1.4")
    @pytest.mark.parametrize("value", ["0.2", "1.25", "2.0"])
    async def test_a_weight_inside_the_range_is_stored(
        self, world: World, value: str
    ) -> None:
        assert await aid(world, "sources", "weight", "alpha", value) == 0

        found = await world.ctx.sources.find_by_id("alpha")
        assert found.weight == float(value)

    @pytest.mark.requirement("FR1.4")
    @pytest.mark.parametrize("value", ["0.19", "2.01", "-1", "nan"])
    async def test_a_weight_outside_the_range_is_refused(
        self, world: World, value: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert await aid(world, "sources", "weight", "alpha", value) == 1

        found = await world.ctx.sources.find_by_id("alpha")
        assert found.weight == 1.0
        assert capsys.readouterr().out == "weight must be between 0.2 and 2.0\n"

    @pytest.mark.parametrize(
        "words", [("enable", "nope"), ("disable", "nope"), ("weight", "nope", "1.0")]
    )
    async def test_an_unknown_source_fails(
        self, world: World, words: tuple[str, ...], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert await aid(world, "sources", *words) == 1
        assert capsys.readouterr().out == "source nope: not_found\n"


class TestPrefs:
    async def test_show_prints_the_profile_and_the_interests_and_stores_nothing(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert await aid(world, "prefs", "show") == 0

        out = capsys.readouterr().out
        assert '"email": "owner@example.org"' in out
        assert '"technical_depth": "practical"' in out
        assert "preferences updated" not in out
        assert await world.database.fetch_all("SELECT * FROM preferences") == []

    async def test_profile_edits_are_stored(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await aid(world, "prefs", "set-email", "new@example.org")
        await aid(world, "prefs", "set-hour", "23")
        await aid(world, "prefs", "set-style", "deep")

        profile = await world.ctx.preferences.profile()
        assert profile.email == "new@example.org"
        assert profile.delivery_hour == 23
        assert profile.digest_style is DigestStyle.DEEP

        assert capsys.readouterr().out.splitlines() == [
            "preferences updated (set-email)",
            "preferences updated (set-hour)",
            "preferences updated (set-style)",
        ]

    async def test_an_edit_that_changes_nothing_writes_nothing(
        self, world: World
    ) -> None:
        await aid(world, "prefs", "set-style", "balanced")
        await aid(world, "prefs", "remove-topic", "absent")

        assert await world.database.fetch_all("SELECT * FROM preferences") == []

    async def test_a_profile_edit_does_not_write_the_interests(
        self, world: World
    ) -> None:
        await aid(world, "prefs", "set-hour", "5")

        rows = await world.database.fetch_all("SELECT key FROM preferences")
        assert [row["key"] for row in rows] == ["profile"]

    async def test_interest_edits_are_stored(self, world: World) -> None:
        await aid(world, "prefs", "set-depth", "deep")
        await aid(world, "prefs", "add-topic", "inference")
        await aid(world, "prefs", "add-keyword", "vllm")
        await aid(world, "prefs", "add-keyword", "crypto", "--exclude")
        await aid(world, "prefs", "follow", "Ada")
        await aid(world, "prefs", "block", "beta")

        assert await world.ctx.preferences.interests() == Interests(
            topics=("inference",),
            keywords_include=("vllm",),
            keywords_exclude=("crypto",),
            followed_authors=("Ada",),
            blocked_sources=("beta",),
            technical_depth=TechnicalDepth.DEEP,
        )


def edit(interests: Interests, action: str, value: str, **flags: bool) -> Interests:
    args = argparse.Namespace(action=action, value=value, exclude=False, **flags)

    return cli._edit_interests(interests, args)


class TestEditInterests:
    def test_adding_a_value_twice_keeps_one(self) -> None:
        once = edit(Interests(), "add-topic", "agents")

        assert edit(once, "add-topic", "agents") == once
        assert once.topics == ("agents",)

    def test_adding_keeps_the_order_of_what_was_there(self) -> None:
        start = Interests(topics=("a", "b"))

        assert edit(start, "add-topic", "c").topics == ("a", "b", "c")

    def test_removing_takes_out_only_that_value(self) -> None:
        start = Interests(topics=("a", "b", "c"))

        assert edit(start, "remove-topic", "b").topics == ("a", "c")
        assert edit(start, "remove-topic", "z") == start

    def test_remove_keyword_clears_it_from_both_lists(self) -> None:
        start = Interests(
            keywords_include=("gpu", "llm"), keywords_exclude=("gpu", "ads")
        )

        edited = edit(start, "remove-keyword", "gpu")

        assert edited.keywords_include == ("llm",)
        assert edited.keywords_exclude == ("ads",)

    def test_exclude_decides_which_keyword_list_grows(self) -> None:
        included = edit(Interests(), "add-keyword", "gpu")

        excluded = cli._edit_interests(
            Interests(),
            argparse.Namespace(action="add-keyword", value="gpu", exclude=True),
        )

        assert (included.keywords_include, included.keywords_exclude) == (("gpu",), ())
        assert (excluded.keywords_include, excluded.keywords_exclude) == ((), ("gpu",))

    def test_block_then_unblock_restores_the_list(self) -> None:
        start = Interests(blocked_sources=("x",))

        blocked = edit(start, "block", "beta")

        assert blocked.blocked_sources == ("x", "beta")
        assert edit(blocked, "unblock", "beta") == start

    def test_follow_adds_an_author(self) -> None:
        assert edit(Interests(), "follow", "Ada").followed_authors == ("Ada",)

    def test_an_unknown_action_changes_nothing(self) -> None:
        start = Interests(topics=("a",))

        assert edit(start, "explode", "a") == start


class TestRunAndLists:
    @pytest.mark.requirement("FR7.1")
    async def test_run_reports_a_schedule_skip_with_status_0(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        world.clock.set(world.clock.now().replace(hour=3))

        assert await aid(world, "run") == 0
        assert capsys.readouterr().out == "before_delivery_hour (digest -)\n"

    async def test_run_with_nothing_to_send_is_not_a_failure(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert await aid(world, "run", "--force") == 0
        assert capsys.readouterr().out == "nothing new to send (digest -)\n"

    async def test_runs_list_shows_a_finished_run(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        world.new_items("alpha", 2)
        outcome = await world.run()
        capsys.readouterr()

        assert await aid(world, "runs", "list") == 0

        assert outcome.status is RunStatus.SENT

        assert capsys.readouterr().out == (
            f"2026-11-02 09:00 -> 09:00   {'sent':<9} {'deliver':<9} sent\n"
        )

    async def test_digests_list_shows_date_status_id_and_subject(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        world.new_items("alpha", 2)
        outcome = await world.run()
        capsys.readouterr()

        assert await aid(world, "digests", "list") == 0

        (line,) = capsys.readouterr().out.splitlines()
        assert line.startswith(f"2026-11-02 sent     {outcome.digest_id} ")

    async def test_stage_commands_report_what_they_did(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        world.new_items("alpha", 2)
        await world.run(dry_run=True, force=True)
        capsys.readouterr()

        assert await aid(world, "stage", "embed") == 0
        assert await aid(world, "stage", "cluster") == 0
        assert await aid(world, "stage", "threads") == 0

        assert capsys.readouterr().out.splitlines() == [
            "embedded 0 item(s)",
            "created 0 event(s), updated 0",
            "linked 2 event(s)",
        ]

    @pytest.mark.requirement("FR1.5")
    async def test_the_fetch_stage_stores_what_the_real_adapters_read(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        published = (world.clock.now() - timedelta(hours=1)).isoformat()
        world.adapters.update(registry.ADAPTERS)

        world.http.serve(
            "https://alpha.example.org/feed",
            '<?xml version="1.0"?><rss version="2.0"><channel><title>Alpha</title>'
            "<item><title>A story</title><link>https://alpha.example.org/a</link>"
            f"<description>Body.</description><pubDate>{published}</pubDate></item>"
            "</channel></rss>",
        )

        assert await aid(world, "stage", "fetch") == 0

        assert capsys.readouterr().out.splitlines() == [
            "fetched 1 item(s), 1 new",
            "  alpha: 1 ok",
            "  beta: 0 error: fetch_failed",
            "  gamma: 0 error: fetch_failed",
        ]

        rows = await world.database.fetch_all("SELECT title FROM items")
        assert [row["title"] for row in rows] == ["A story"]

    async def test_an_unknown_stage_fails(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = await cli._stage(world.ctx, argparse.Namespace(name="rank"))

        assert code == 1
        assert capsys.readouterr().out == "unknown stage: rank\n"

    async def test_migrate_and_seed_report_nothing_new_on_a_built_database(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert await aid(world, "migrate") == 0
        assert await aid(world, "seed") == 0

        assert capsys.readouterr().out == (
            "applied 0 migration(s)\nseeded 0 new source(s)\n"
        )


class TestThreads:
    async def thread_id(self, world: World) -> str:
        world.new_items("alpha", 1)
        await world.run()
        (row,) = await world.database.fetch_all("SELECT id FROM threads")

        return str(row["id"])

    async def test_pin_and_unpin_change_the_thread(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        thread_id = await self.thread_id(world)
        capsys.readouterr()

        assert await aid(world, "threads", "pin", thread_id) == 0
        pinned = await world.ctx.threads.find_by_id(thread_id)
        assert await aid(world, "threads", "unpin", thread_id) == 0
        unpinned = await world.ctx.threads.find_by_id(thread_id)

        assert (pinned.pinned, unpinned.pinned) == (True, False)

        assert capsys.readouterr().out == (
            f"thread {thread_id} pinned\nthread {thread_id} unpinned\n"
        )

    @pytest.mark.parametrize("action", ["pin", "unpin"])
    async def test_an_unknown_thread_fails(
        self, world: World, action: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert await aid(world, "threads", action, "thr-none") == 1
        assert capsys.readouterr().out == "no thread thr-none\n"

    async def test_list_marks_a_pinned_thread(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        thread_id = await self.thread_id(world)
        await aid(world, "threads", "list")
        await aid(world, "threads", "pin", thread_id)
        capsys.readouterr()

        await aid(world, "threads", "list")

        (line,) = capsys.readouterr().out.splitlines()
        assert line.startswith(f"pinned  1d 2026-11-02 {thread_id} ")


class TestMain:
    def test_main_runs_the_command_on_the_default_context_and_closes_it(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        closed: list[str] = []
        execute = cli._execute

        async def execute_over_fakes(
            found: cli.Command, args: argparse.Namespace
        ) -> int:
            world = await build_world()
            close = world.ctx.close

            async def close_and_record() -> None:
                closed.append("closed")
                await close()

            monkeypatch.setattr(world.ctx, "close", close_and_record)
            monkeypatch.setattr(context, "default", lambda adapters: world.ctx)

            return await execute(found, args)

        monkeypatch.setattr("sys.argv", ["aid", "sources", "weight", "alpha", "9"])
        monkeypatch.setattr(cli.logging, "configure", lambda **_: None)
        monkeypatch.setattr(cli, "_execute", execute_over_fakes)

        with pytest.raises(SystemExit) as stopped:
            cli.main()

        assert stopped.value.code == 1
        assert closed == ["closed"]
        assert "weight must be between" in capsys.readouterr().out

    def test_serve_goes_to_the_api_with_the_configured_address(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        served: list[dict[str, object]] = []
        monkeypatch.setattr("sys.argv", ["aid", "serve"])
        monkeypatch.setattr(cli.logging, "configure", lambda **_: None)
        monkeypatch.setattr(cli.api_app, "serve", lambda **where: served.append(where))

        cli.main()

        assert served == [{"host": "127.0.0.1", "port": 8000}]

    def test_a_cancelled_command_exits_with_143(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def cancelled(found: cli.Command, args: argparse.Namespace) -> int:
            raise asyncio.CancelledError

        monkeypatch.setattr("sys.argv", ["aid", "seed"])
        monkeypatch.setattr(cli.logging, "configure", lambda **_: None)
        monkeypatch.setattr(cli, "_execute", cancelled)

        with pytest.raises(SystemExit) as stopped:
            cli.main()

        assert stopped.value.code == 143

    def test_sigterm_cancels_the_command_and_the_context_is_still_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`docker stop` sends SIGTERM. The command checks that a handler is in place
        before it signals its own process, so a missing handler fails the test and
        does not end the test run."""

        closed: list[str] = []
        execute = cli._execute

        async def stopped_from_outside(
            ctx: AbstractContext, args: argparse.Namespace
        ) -> int:
            assert signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(0.5)  # smell: the signal cancels this wait

            return 0

        async def execute_over_fakes(
            found: cli.Command, args: argparse.Namespace
        ) -> int:
            world = await build_world()
            close = world.ctx.close

            async def close_and_record() -> None:
                closed.append("closed")
                await close()

            monkeypatch.setattr(world.ctx, "close", close_and_record)
            monkeypatch.setattr(context, "default", lambda _adapters: world.ctx)

            return await execute(found, args)

        monkeypatch.setattr("sys.argv", ["aid", "seed"])
        monkeypatch.setattr(cli.logging, "configure", lambda **_: None)
        monkeypatch.setitem(cli._COMMANDS, "seed", stopped_from_outside)
        monkeypatch.setattr(cli, "_execute", execute_over_fakes)

        with pytest.raises(SystemExit) as stopped:
            cli.main()

        assert stopped.value.code == 143
        assert closed == ["closed"]


@pytest.mark.requirement("QA7")
class TestVerify:
    """The command line of `aid verify` and the exit status of the process, which is
    what a timer or a deploy script reads. What the command finds in a database is in
    `tests/integration/test_verify.py`."""

    def test_no_forced_runs_are_assumed(self) -> None:
        assert parse("verify").forced_runs == 0
        assert parse("verify", "--forced-runs", "2").forced_runs == 2

    @pytest.mark.parametrize("words", [["--forced-runs"], ["--forced-runs", "two"]])
    def test_a_count_that_is_not_a_number_exits_with_status_2(
        self, words: Sequence[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as stopped:
            parse("verify", *words)

        assert stopped.value.code == 2

    @pytest.mark.parametrize(("weight", "status"), [(2.0, None), (2.5, 1)])
    def test_the_process_exits_with_1_when_an_invariant_is_violated(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        weight: float,
        status: int | None,
    ) -> None:
        execute = cli._execute

        async def execute_over_fakes(
            found: cli.Command, args: argparse.Namespace
        ) -> int:
            world = await build_world()

            await world.database.execute(
                "UPDATE sources SET weight = ? WHERE id = 'alpha'", (weight,)
            )

            monkeypatch.setattr(context, "default", lambda _adapters: world.ctx)

            return await execute(found, args)

        monkeypatch.setattr("sys.argv", ["aid", "verify"])
        monkeypatch.setattr(cli.logging, "configure", lambda **_: None)
        monkeypatch.setattr(cli, "_execute", execute_over_fakes)
        stopped: int | str | None = None

        try:
            cli.main()
        except SystemExit as exit_:
            stopped = exit_.code

        assert stopped == status

        assert capsys.readouterr().out.splitlines() == (
            ["no invariant is violated"]
            if status is None
            else ["I6: source alpha has weight 2.5"]
        )
