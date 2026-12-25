"""Looks through the files git tracks for text that is shaped like a real secret.

    uv run python scripts/check_secrets.py

The canaries of `tests/test.env` prove that the service does not let a secret out.
They say nothing about a real key pasted into a test, a fixture or a document, which
is the other way a secret gets published. This script reads every tracked file and
reports:

1. Text with the shape of a known kind of credential: a provider key (`sk-...`,
   `re_...`), a GitHub or Slack token, an AWS key id, a private key block, a signed
   web token.
2. A value of twenty or more characters given to a name that ends in KEY, TOKEN,
   SECRET, COOKIE or PASSWORD, unless the value says that it is a placeholder.
3. A tracked environment file other than the two that hold placeholders.

It is a search for shapes and finds no secret that has none, such as a short
password in a sentence. It exits with 1 when it reports anything."""

import re
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_SHAPES = {
    "provider key": re.compile(
        r"\b(?:sk|re|pk|rk)[-_](?:live_|test_|proj-)?[A-Za-z0-9]{24,}"
    ),
    "GitHub token": re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{30,}"),
    "Slack token": re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{20,}"),
    "AWS key id": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "signed web token": re.compile(
        r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    ),
}
_ASSIGNMENT = re.compile(
    r"""\b[A-Za-z0-9_]*(?i:KEY|TOKEN|SECRET|COOKIE|PASSWORD)\b["']?\s*[=:]\s*["']?"""
    r"""(?P<value>[A-Za-z0-9+/_=;\- ]{20,})"""
)
# A value with one of these in it is a placeholder. A value with a space, a dot or a
# bracket before its twentieth character is code or prose and is not matched.
_PLACEHOLDER = re.compile(
    r"canary|test|example|placeholder|change|your|dummy|fake|sample|0123456789",
    re.IGNORECASE,
)
_ENVIRONMENT_FILES_ALLOWED = {".env.example", "tests/test.env"}
_ENVIRONMENT_FILE = re.compile(r"(^|/)\.env(\.|$)|\.env$|\.pem$|(^|/)id_(rsa|ed25519)$")


def findings_in(path: str, text: str) -> list[str]:
    """What one file has, as `path:line: kind`. The matched text is not printed:
    the report of a CI job is public where the repository is."""

    found: list[str] = []

    for number, line in enumerate(text.splitlines(), start=1):
        found.extend(
            f"{path}:{number}: {kind}"
            for kind, shape in _SHAPES.items()
            if shape.search(line) is not None
        )

        assigned = _ASSIGNMENT.search(line)

        if assigned is None:
            continue

        value = assigned["value"].strip()
        word = value.split(" ", maxsplit=1)[0]

        if len(word) >= 20 and _PLACEHOLDER.search(value) is None:
            found.append(f"{path}:{number}: long value given to a secret name")

    return found


def file_findings(path: str) -> list[str]:
    if path in _ENVIRONMENT_FILES_ALLOWED:
        return []

    if _ENVIRONMENT_FILE.search(path) is not None:
        return [f"{path}: an environment or key file is tracked"]

    return []


def tracked_files() -> list[str]:
    listed = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )

    return [path for path in listed.stdout.split("\0") if path != ""]


def findings() -> list[str]:
    found: list[str] = []

    for path in tracked_files():
        found.extend(file_findings(path))

        try:
            text = (_ROOT / path).read_text(encoding="utf-8")
        except UnicodeDecodeError, FileNotFoundError:
            continue

        found.extend(findings_in(path, text))

    return found


def main() -> None:
    found = findings()

    for finding in found:
        print(finding)  # noqa: T201

    if found:
        sys.exit(1)

    count = len(tracked_files())
    print(f"no text shaped like a secret in {count} tracked files")  # noqa: T201


if __name__ == "__main__":
    main()
