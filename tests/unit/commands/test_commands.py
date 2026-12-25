"""The version 4 command line: which command runs, the exit code of the process, and
the rule that every operator command names who runs it."""

import argparse
from collections.abc import Iterator
from collections.abc import Sequence

import pytest

from app import cli
from app import settings
from app.commands import admin

DATABASE = "postgresql://aid@db.example/aid"
ADMIN_COMMANDS = [
    "pause delivery_paused",
    "resume signup_paused",
    "edition hold e1",
    "edition release e1",
    "edition revoke e1",
    "event unpublish e1 v1",
    "user suspend a@example.org",
    "user canary a@example.org",
    "user canary a@example.org --off",
    "user delete a@example.org",
    "user export a@example.org",
    "users deprovision --file leavers.txt",
    "source add s1 --name S --category media --language en --config {}",
    "source enable s1",
    "source disable s1",
]


def exit_code(monkeypatch: pytest.MonkeyPatch, words: Sequence[str]) -> object:
    monkeypatch.setattr("sys.argv", ["aid", *words])
    monkeypatch.setattr(cli.logging, "configure", lambda **_: None)

    try:
        cli.main()
    except SystemExit as stopped:
        return stopped.code

    return 0


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """`tests/test.env` holds the rest of what every version 4 command needs."""
    monkeypatch.setattr(settings, "DATABASE_URL", DATABASE)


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
    @pytest.mark.usefixtures("configured")
    @pytest.mark.parametrize(
        ("line", "name"),
        [
            ("migrate", "migrate"),
            ("serve", "serve"),
            ("deliver", "deliver"),
            ("content", "content"),
            ("content --once --dry-run", "content"),
            ("maintain", "maintain"),
            ("admin pause delivery_paused --actor ops", "admin"),
            ("import-legacy old.sqlite3 --email a@example.org", "import-legacy"),
        ],
    )
    def test_a_command_not_written_yet_says_so_and_exits_with_1(
        self,
        line: str,
        name: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert exit_code(monkeypatch, line.split()) == 1
        assert capsys.readouterr().out == f"aid {name}: not implemented yet\n"

    @pytest.mark.parametrize(
        "line", ["deliver", "content", "admin pause delivery_paused --actor ops"]
    )
    def test_a_command_without_its_settings_exits_with_3_and_names_them(
        self,
        line: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert exit_code(monkeypatch, line.split()) == 3

        printed = capsys.readouterr()
        assert printed.err == "configuration: DATABASE_URL is not set\n"
        assert printed.out == ""

    def test_a_version_3_command_without_its_settings_exits_with_3(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(settings, "_ABSENT", {"OWNER_EMAIL"})

        assert exit_code(monkeypatch, ["seed"]) == 3
        assert capsys.readouterr().err == "configuration: OWNER_EMAIL is not set\n"

    @pytest.mark.parametrize("name", ["migrate", "serve", "maintain", "run"])
    def test_without_a_database_server_a_shared_command_is_the_version_3_one(
        self, name: str
    ) -> None:
        assert cli._version_4_name(name) is None

    @pytest.mark.usefixtures("configured")
    def test_with_one_only_the_shared_commands_change(self) -> None:
        assert cli._version_4_name("serve") == "serve"
        assert cli._version_4_name("run") is None


class TestConfigCheck:
    @pytest.mark.usefixtures("configured")
    def test_a_complete_configuration_exits_with_0(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert exit_code(monkeypatch, ["config", "check"]) == 0
        assert capsys.readouterr().out.splitlines() == [
            f"{command}: ok" for command in settings.REQUIRED
        ]

    def test_what_is_missing_is_printed_per_command_and_exits_with_3(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(settings, "COMPANY_ADDRESS", "")

        words = ["config", "check", "--command", "deliver", "--command", "migrate"]

        assert exit_code(monkeypatch, words) == 3
        assert capsys.readouterr().out.splitlines() == [
            "deliver: not ready",
            "  DATABASE_URL is not set",
            "  COMPANY_ADDRESS is not set",
            "migrate: not ready",
            "  DATABASE_URL is not set",
        ]

    @pytest.mark.usefixtures("configured")
    def test_one_command_is_checked_without_the_secrets_of_the_others(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "LLM_API_KEY", "")
        monkeypatch.setattr(settings, "RESEND_API_KEY", "")

        assert exit_code(monkeypatch, ["config", "check", "--command", "serve"]) == 0
        assert exit_code(monkeypatch, ["config", "check"]) == 3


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

        assert all(
            any(f"admin {line}".startswith(path) for line in ADMIN_COMMANDS)
            for path in found
        )
        assert len(found) == 14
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
