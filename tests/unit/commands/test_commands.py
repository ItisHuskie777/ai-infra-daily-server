"""The command line: which command runs, the exit code of the process, and
the rule that every operator command names who runs it."""

import argparse
import asyncio
import ipaddress
from collections.abc import Iterator
from collections.abc import Sequence

import pytest

from app import cli
from app import settings
from app.commands import admin
from app.version import VERSION

ADMIN_COMMANDS = [
    "pause delivery_paused",
    "resume signup_paused",
    "edition hold e1",
    "edition release e1",
    "edition revoke e1",
    "event unpublish v1",
    "event republish v1",
    "user status a@example.org",
    "user suspend a@example.org",
    "user unsuspend a@example.org",
    "user unsuppress a@example.org",
    "user unlink a@example.org",
    "user canary a@example.org",
    "user canary a@example.org --off",
    "user delete a@example.org",
    "user export a@example.org",
    "users deprovision --file leavers.txt",
    "users deleted --since 2026-12-01",
    "editions min-hold --minutes 30",
    "digests requeue --date 2026-12-24",
    "suppressions lift --reason hard_bounce --since 2026-12-24 --until 2026-12-25",
    "source add s1 --name S --category media --language en --config {}",
    "source enable s1",
    "source disable s1",
    "source retry s1",
]


def exit_code(monkeypatch: pytest.MonkeyPatch, words: Sequence[str]) -> object:
    monkeypatch.setattr("sys.argv", ["aid", *words])
    monkeypatch.setattr(cli.logging, "configure", lambda **_: None)

    try:
        cli.main()
    except SystemExit as stopped:
        return stopped.code

    return 0


def leaves(
    parser: argparse.ArgumentParser, path: str = "admin"
) -> Iterator[tuple[str, argparse.ArgumentParser]]:
    groups = [
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    ]

    if not groups:
        yield path, parser

    for group in groups:
        for name, child in group.choices.items():
            yield from leaves(child, f"{path} {name}")


class TestDispatch:
    @pytest.mark.parametrize(
        "line",
        [
            "deliver",
            "content",
            "admin pause delivery_paused --actor ops",
            "import-legacy old.sqlite3 --email a@example.org",
        ],
    )
    def test_a_command_without_its_settings_exits_with_3_and_names_them(
        self,
        line: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(settings, "DATABASE_URL", "")

        assert exit_code(monkeypatch, line.split()) == 3

        printed = capsys.readouterr()
        assert printed.err == "configuration: DATABASE_URL is not set\n"
        assert printed.out == ""

    def test_a_cancelled_command_exits_with_143(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def cancelled(_args: argparse.Namespace) -> int:
            raise asyncio.CancelledError

        monkeypatch.setitem(cli._COMMANDS, "deliver", cancelled)

        assert exit_code(monkeypatch, ["deliver"]) == 143

    def test_the_version_is_that_of_the_product(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert exit_code(monkeypatch, ["--version"]) == 0
        assert capsys.readouterr().out == f"aid {VERSION}\n"


class TestConfigCheck:
    def test_a_complete_configuration_exits_with_0(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert exit_code(monkeypatch, ["config", "check", "--allow-examples"]) == 0

        assert capsys.readouterr().out.splitlines() == [
            f"{command}: ok" for command in settings.REQUIRED
        ]

    def test_what_is_missing_is_printed_per_command_and_exits_with_3(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(settings, "DATABASE_URL", "")
        monkeypatch.setattr(settings, "COMPANY_ADDRESS", "")

        words = [
            "config",
            "check",
            "--allow-examples",
            "--command",
            "deliver",
            "--command",
            "migrate",
        ]

        assert exit_code(monkeypatch, words) == 3

        assert capsys.readouterr().out.splitlines() == [
            "deliver: not ready",
            "  DATABASE_URL is not set",
            "  COMPANY_ADDRESS is not set",
            "migrate: not ready",
            "  DATABASE_URL is not set",
        ]

    def test_one_command_is_checked_without_the_secrets_of_the_others(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "LLM_API_KEY", "")
        monkeypatch.setattr(settings, "RESEND_API_KEY", "")

        assert (
            exit_code(
                monkeypatch,
                ["config", "check", "--allow-examples", "--command", "serve"],
            )
            == 0
        )

        assert exit_code(monkeypatch, ["config", "check", "--allow-examples"]) == 3

    def test_values_of_the_examples_are_reported_and_not_quoted(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        for name, value in (
            ("DATABASE_URL", "postgresql://aid_api@db.internal/aid"),
            ("PUBLIC_BASE_URL", "https://digest.example.org"),
            ("PRIVACY_URL", "https://intranet.company/privacy"),
            ("SUPPORT_EMAIL", "help@company.invalid"),
            ("SIGNUP_ALLOWED_DOMAINS", ("company.com",)),
            ("TRUSTED_PROXIES", (ipaddress.ip_network("192.0.2.0/24"),)),
        ):
            monkeypatch.setattr(settings, name, value)

        assert exit_code(monkeypatch, ["config", "check", "--command", "serve"]) == 3

        assert capsys.readouterr().out.splitlines() == [
            "serve: not ready",
            "  PUBLIC_BASE_URL still holds an example",
            "  SUPPORT_EMAIL still holds an example",
            "  TRUSTED_PROXIES still holds an example",
        ]

    @pytest.mark.parametrize(
        ("name", "said"),
        [
            ("DELIVERY_DAILY_CPA", "is not a setting; DELIVERY_DAILY_CAP is"),
            ("SECRET_KEY", "is not a setting; SECRET_KEYS is"),
            ("EMAIL_COLOUR", "is not a setting"),
        ],
    )
    def test_a_name_that_nothing_reads_is_reported(
        self,
        name: str,
        said: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(
            settings, "ENVIRONMENT_NAMES", frozenset({name, "PATH", "KUBERNETES_PORT"})
        )

        words = ["config", "check", "--allow-examples", "--command", "deliver"]

        assert exit_code(monkeypatch, words) == 3

        assert capsys.readouterr().out.splitlines() == [
            "deliver: ok",
            "environment: not ready",
            f"  {name} {said}",
        ]

    @pytest.mark.parametrize("name", ["AID_API_PORT_9090_TCP", "LANG", "HTTP_PROXY"])
    def test_the_other_variables_of_a_container_are_left_alone(
        self, name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "ENVIRONMENT_NAMES", frozenset({name}))

        assert exit_code(monkeypatch, ["config", "check", "--allow-examples"]) == 0


class TestAdmin:
    @pytest.mark.parametrize("line", ADMIN_COMMANDS)
    def test_every_operator_command_is_refused_without_an_actor(
        self, line: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        parser = cli._build_parser()
        words = ["admin", *line.split()]

        assert parser.parse_args([*words, "--actor", "ops"]).actor == "ops"

        with pytest.raises(SystemExit) as stopped:
            parser.parse_args(words)

        assert stopped.value.code == 2
        assert "--actor" in capsys.readouterr().err

    def test_no_operator_command_is_missing_from_the_list_above(self) -> None:
        parser = argparse.ArgumentParser()
        admin.configure(parser)
        found = dict(leaves(parser))
        # It changes nothing and names no reader.
        del found["admin status"]

        assert all(
            any(f"admin {line}".startswith(path) for line in ADMIN_COMMANDS)
            for path in found
        )

        assert len(found) == 23
        assert all("--actor" in leaf.format_usage() for leaf in found.values())

    @pytest.mark.parametrize("actor", ["", "  ", "ops\nforged line"])
    def test_an_actor_has_to_be_a_name_on_one_line(
        self, actor: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as stopped:
            cli._build_parser().parse_args(
                ["admin", "pause", "delivery_paused", "--actor", actor]
            )

        assert stopped.value.code == 2

    @pytest.mark.parametrize(
        "line",
        [
            "admin",
            "admin pause everything --actor ops",
            "admin user --actor ops",
            "admin users deleted --since yesterday --actor ops",
            "admin suppressions lift --reason complaint --since 2026-12-24 "
            "--until 2026-12-25 --actor ops",
            "config",
            "config check --command run",
            "import-legacy old.sqlite3",
        ],
    )
    def test_a_bad_command_line_exits_with_2(
        self,
        line: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert exit_code(monkeypatch, line.split()) == 2
