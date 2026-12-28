"""Plants small faults in the code and says which of them no test notices.

    uv run --env-file tests/test.env python -m scripts.mutate \\
        --minutes 60 --seed 1 --report reports/mutants.md app/delivery app/repositories

Each fault changes one operator, number or word, in Python or in the SQL of a string. It
is planted in a copy of the repository, and the fast tests run on SQLite until the first
one fails. Which faults are tried is drawn anew for each seed, until the time is up.

A fault that survives is a question and not a finding: some change nothing that can be
seen, and some are caught by the tests on PostgreSQL, which are left out for their time.
So this is a report and no gate."""

import argparse
import io
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tokenize
from collections.abc import Iterator
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

_ROOT = Path(__file__).resolve().parent.parent
_COPIED = ("app", "migrations", "templates", "tests", "scripts", "deploy", "docs")
_COPIED_FILES = ("pyproject.toml", "uv.lock", "README.md", ".env.example")
# The tests that are likely to notice a fault come first.
_TESTS = {
    "app/delivery": ("tests/unit/delivery", "tests/integration/delivery"),
    "app/repositories": (
        "tests/unit/repositories",
        "tests/integration",
        "tests/web",
    ),
    "app/web": ("tests/web",),
}
_TEST_MINUTES = 15
_WORDS = {
    "<": "<=",
    "<=": "<",
    ">": ">=",
    ">=": ">",
    "==": "!=",
    "!=": "==",
    "+": "-",
    "-": "+",
    "and": "or",
    "or": "and",
    "not": "",
    "min": "max",
    "max": "min",
    "True": "False",
    "False": "True",
}
_SQL = {
    " AND ": " OR ",
    " NOT EXISTS ": " EXISTS ",
    " IS NOT NULL": " IS NULL",
    " IS NULL": " IS NOT NULL",
    " >= ": " > ",
    " <= ": " < ",
    " > ": " >= ",
    " < ": " <= ",
    " + 1": " + 0",
    " DESC": " ASC",
}
_SQL_FOUND = re.compile("|".join(sorted(map(re.escape, _SQL), key=len, reverse=True)))
_STRINGS = {tokenize.STRING, tokenize.FSTRING_MIDDLE}
_BEFORE_A_DOCSTRING = {tokenize.INDENT, tokenize.NEWLINE, tokenize.NL}


class Fault(NamedTuple):
    path: str
    line: int
    start: int
    end: int
    old: str
    new: str

    def plant(self, text: str) -> str:
        lines = text.splitlines(keepends=True)
        line = lines[self.line - 1]
        lines[self.line - 1] = line[: self.start] + self.new + line[self.end :]

        return "".join(lines)


def faults_in(path: str, text: str) -> Iterator[Fault]:
    before = tokenize.NEWLINE

    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        line, column = token.start
        is_one_line = token.end[0] == line

        if token.type in _STRINGS and is_one_line and before not in _BEFORE_A_DOCSTRING:
            for found in _SQL_FOUND.finditer(token.string):
                yield Fault(
                    path=path,
                    line=line,
                    start=column + found.start(),
                    end=column + found.end(),
                    old=found[0],
                    new=_SQL[found[0]],
                )
        elif token.type in {tokenize.OP, tokenize.NAME} and token.string in _WORDS:
            yield Fault(
                path, line, column, token.end[1], token.string, _WORDS[token.string]
            )
        elif token.type == tokenize.NUMBER and token.string.isdecimal():
            more = str(int(token.string) + 1)
            yield Fault(path, line, column, token.end[1], token.string, more)

        if token.type != tokenize.COMMENT:
            before = token.type


def _find(folders: Sequence[str]) -> list[Fault]:
    return [
        fault
        for folder in folders
        for path in sorted((_ROOT / folder).rglob("*.py"))
        for fault in faults_in(
            path.relative_to(_ROOT).as_posix(), path.read_text(encoding="utf-8")
        )
    ]


def _copy(target: Path) -> None:
    for folder in _COPIED:
        shutil.copytree(
            _ROOT / folder,
            target / folder,
            ignore=shutil.ignore_patterns("__pycache__"),
        )

    for file in _COPIED_FILES:
        shutil.copy(_ROOT / file, target)


def _is_noticed(copy: Path, tests: Sequence[str]) -> bool:
    """Tests that never end have noticed it too."""

    try:
        ended = subprocess.run(
            [
                *(sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider"),
                *("-m", "not slow and not postgres"),
                *tests,
            ],
            cwd=copy,
            # The installed package is the one of the repository.
            env={**os.environ, "PYTHONPATH": str(copy), "PYTHONDONTWRITEBYTECODE": "1"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_TEST_MINUTES * 60,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return True

    return ended.returncode != 0


def _try(copy: Path, fault: Fault) -> bool:
    path = copy / fault.path
    text = path.read_text(encoding="utf-8")
    path.write_text(fault.plant(text), encoding="utf-8")

    try:
        folder = next(folder for folder in _TESTS if fault.path.startswith(folder))

        return _is_noticed(copy, _TESTS[folder])
    finally:
        path.write_text(text, encoding="utf-8")


def report(survived: Sequence[Fault], *, tried: int, of: int, seed: int) -> str:
    rows = [
        f"| `{path}:{line}` | `{old.strip()}` | `{new.strip()}` |"
        for path, line, _, _, old, new in sorted(survived)
    ]

    return "\n".join(
        [
            "# Faults that no test noticed",
            "",
            f"{len(survived)} of {tried} tried, out of {of} there are (seed {seed}).",
            "",
            "| Place | Was | Became |",
            "| --- | --- | --- |",
            *rows,
            "",
        ]
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Plant faults and run the tests.")
    parser.add_argument("folders", nargs="+", choices=_TESTS)
    parser.add_argument("--minutes", type=float, required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    faults = _find(args.folders)
    random.Random(args.seed).shuffle(faults)
    survived: list[Fault] = []
    tried = 0

    with tempfile.TemporaryDirectory(prefix="aid-mutants-") as created:
        copy = Path(created)
        _copy(copy)

        if any(_is_noticed(copy, _TESTS[folder]) for folder in args.folders):
            sys.stderr.write("the tests fail without any fault\n")

            return 1

        ends_at = time.monotonic() + args.minutes * 60

        while tried < len(faults) and time.monotonic() < ends_at:
            fault = faults[tried]
            tried += 1

            if not _try(copy, fault):
                survived.append(fault)

    text = report(survived, tried=tried, of=len(faults), seed=args.seed)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(text, encoding="utf-8")
    sys.stdout.write(text)

    return 0


if __name__ == "__main__":
    sys.exit(main())
