"""The search for secrets in the tracked files is a test tool, so it is tested: each
shape must be reported in a small text that has it, and ordinary text must not.

The samples are put together from pieces, so that this file has no text of the
shapes it describes and the search can be run over it."""

import pytest

from scripts import check_secrets

pytestmark = pytest.mark.requirement("QA6a")

_BODY = "4f9a2c7e1b8d3a6f0c5e9b2d7a1f4c8e"


@pytest.mark.parametrize(
    ("kind", "text"),
    [
        ("provider key", "sk-" + _BODY),
        ("provider key", "client = Client('sk-" + "proj-" + _BODY + "')"),
        ("provider key", "re_" + _BODY),
        ("GitHub token", "ghp_" + _BODY + "abcd"),
        ("Slack token", "xoxb-" + "1234567890-" + _BODY),
        ("AWS key id", "AKIA" + "IOSFODNN7EXAMPLQ"),
        ("private key", "-----BEGIN OPENSSH " + "PRIVATE KEY-----"),
        ("private key", "-----BEGIN " + "PRIVATE KEY-----"),
        (
            "signed web token",
            "eyJ"
            + "hbGciOiJIUzI1NiJ9"
            + ".eyJ"
            + "zdWIiOiIxMjM0NTY3ODkwIn0"
            + "."
            + _BODY,
        ),
    ],
    # NOTE: Without names pytest puts each text into the test's id, and the id into
    # every report it writes. A JUnit file of this test then has all nine shapes.
    ids=[
        "provider-key",
        "provider-key-in-code",
        "second-provider-key",
        "github-token",
        "slack-token",
        "aws-key-id",
        "openssh-private-key",
        "private-key",
        "signed-web-token",
    ],
)
def test_a_known_shape_is_reported_with_its_line_and_without_its_text(
    kind: str, text: str
) -> None:
    found = check_secrets.findings_in("docs/x.md", f"first line\nbefore {text} after\n")

    assert found == [f"docs/x.md:2: {kind}"]


@pytest.mark.parametrize(
    "line",
    [
        "OWNER_TOKEN=" + _BODY,
        "FEEDBACK_SECRET = '" + _BODY + "'",
        '"api_key": "' + _BODY + '"',
        "DB_PASSWORD: " + _BODY,
        "X_COOKIE=auth_token=" + _BODY + "; ct0=" + _BODY,
    ],
    ids=["owner-token", "feedback-secret", "api-key", "password", "cookie"],
)
def test_a_long_value_given_to_a_secret_name_is_reported(line: str) -> None:
    assert check_secrets.findings_in("x.env", line) == [
        "x.env:1: long value given to a secret name"
    ]


@pytest.mark.parametrize(
    "line",
    [
        "",
        "OWNER_TOKEN=",
        "OWNER_TOKEN=short",
        "OWNER_TOKEN=canary-owner-token-2c9e5f7a10",
        "RESEND_API_KEY=change-me-to-the-key-of-your-account",
        "TOKEN = settings.OWNER_TOKEN",
        '"OWNER_TOKEN": settings.OWNER_TOKEN,',
        "FEEDBACK_SECRET: the key that signs the links in an email",
        "MIN_SECRET_LENGTH = 20",
        "a digest id such as 4f9a2c7e1b8d3a6f0c5e9b2d7a1f4c8e is no secret",
        "sk-test",
        "the prefix re_ alone",
    ],
)
def test_ordinary_text_is_not_reported(line: str) -> None:
    assert check_secrets.findings_in("x.py", line) == []


@pytest.mark.parametrize(
    "path", [".env", "deploy/.env.production", "prod.env", "keys/server.pem", "id_rsa"]
)
def test_a_tracked_environment_or_key_file_is_reported(path: str) -> None:
    assert check_secrets.file_findings(path) == [
        f"{path}: an environment or key file is tracked"
    ]


@pytest.mark.parametrize(
    "path", [".env.example", "tests/test.env", "app/settings.py", "docs/environment.md"]
)
def test_the_two_placeholder_files_and_ordinary_files_are_accepted(path: str) -> None:
    assert check_secrets.file_findings(path) == []


def _needs_a_checkout() -> None:
    if not (check_secrets._ROOT / ".git").exists():
        pytest.skip("a mutation tool runs the tests in a copy that git does not track")


def test_the_tracked_files_of_this_repository_have_nothing_shaped_like_a_secret() -> (
    None
):
    """The check itself: it runs in the fast CI job with the other unit tests."""

    _needs_a_checkout()

    assert len(check_secrets.tracked_files()) > 250
    assert check_secrets.findings() == []


def test_the_command_prints_the_findings_and_exits_with_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(check_secrets, "findings", lambda: ["a.py:3: private key"])

    with pytest.raises(SystemExit) as stopped:
        check_secrets.main()

    assert stopped.value.code == 1
    assert capsys.readouterr().out == "a.py:3: private key\n"


def test_the_command_says_how_many_files_it_read_when_it_finds_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _needs_a_checkout()

    check_secrets.main()

    assert "no text shaped like a secret in" in capsys.readouterr().out
