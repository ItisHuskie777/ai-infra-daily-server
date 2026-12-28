"""Checks the rules of the project style guide that ruff and mypy do not know.

    uv run python scripts/check_style.py [--fix]

1. An expected failure is returned as a value. A `raise` that names an exception is
   allowed only where a framework demands it, and each such place is listed in
   `_RAISES_ALLOWED` with its reason. A bare `raise` that passes an exception on is
   always allowed.
2. A log call has a constant message; the values go in `extra`. A message built with an
   f-string or `%` cannot be selected by a test or grouped by a log tool.
3. An `Implements*` class is abstract.
4. Imports point inward: only the command line imports the web package, the delivery
   workers, the content run or the maintenance; those four do not import each other;
   and the repositories do not import the pipeline.
5. A module of the service has no docstring, and a `match` has a `case _:`. In a command
   that case does no work, since it is what a forgotten or misspelt action falls into:
   it awaits nothing.
6. In a function, a compound statement and one of several lines have a blank line on
   both sides; a jump and what follows a docstring have one before them. Other
   statements stand together, except in a test, whose phases are set apart.

Rules 1 to 5 are for `app`, rule 6 is for all Python code. `--fix` mends rule 6.

The style guide itself is not in this repository, so the rules are restated here."""

import argparse
import ast
import sys
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_APP = _ROOT / "app"
_COMPOUND = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.With,
    ast.AsyncWith,
    ast.Try,
    ast.TryStar,
    ast.Match,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
)
_JUMPS = (ast.Return, ast.Raise, ast.Break, ast.Continue)
# The formatter puts a blank line after these.
_IMPORTS = (ast.Import, ast.ImportFrom)
_LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical"}
_RAISES_ALLOWED = {
    ("commands/admin.py", "_actor"): "argparse rejects a value by ArgumentTypeError",
}
_COMMAND_LINE = ("app.cli", "app.commands")
_PROGRAMS = ("app.web", "app.delivery", "app.content", "app.maintenance")
# Rules for texts and links that know nothing of a run: the delivery applies them again.
_SHARED = frozenset({"app.content.clean_text", "app.content.link_policy"})
_FORBIDDEN_IMPORTS = {
    **{
        program.removeprefix("app."): (
            *_COMMAND_LINE,
            *(other for other in _PROGRAMS if other != program),
        )
        for program in _PROGRAMS
    },
    "pipeline": (*_COMMAND_LINE, *_PROGRAMS),
    "sources": (*_COMMAND_LINE, *_PROGRAMS),
    "repositories": (*_COMMAND_LINE, *_PROGRAMS, "app.pipeline", "app.sources"),
    "adapters": (*_COMMAND_LINE, *_PROGRAMS, "app.pipeline", "app.repositories"),
}


def _function_of(tree: ast.Module, node: ast.AST) -> str:
    for candidate in ast.walk(tree):
        if isinstance(candidate, ast.FunctionDef | ast.AsyncFunctionDef) and any(
            child is node for child in ast.walk(candidate)
        ):
            return candidate.name

    return "<module>"


def _raises(tree: ast.Module, name: str) -> list[str]:
    found: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Raise) or node.exc is None:
            continue

        function = _function_of(tree, node)

        if (name, function) not in _RAISES_ALLOWED:
            found.append(f"{name}:{node.lineno}: raise in {function}()")

    return found


def _log_messages(tree: ast.Module, name: str) -> list[str]:
    found: list[str] = []

    for node in ast.walk(tree):
        is_log_call = (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _LOG_METHODS
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "logger"
        )

        if not is_log_call:
            continue

        assert isinstance(node, ast.Call)
        message = node.args[0] if node.args else None

        if not (isinstance(message, ast.Constant) and isinstance(message.value, str)):
            found.append(f"{name}:{node.lineno}: log message is not a constant")

    return found


def _interfaces(tree: ast.Module, name: str) -> list[str]:
    found: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or not node.name.startswith("Implements"):
            continue

        bases = {base.id for base in node.bases if isinstance(base, ast.Name)}

        if "ABC" not in bases:
            found.append(f"{name}:{node.lineno}: {node.name} is not an ABC")

    return found


def _imports(tree: ast.Module, name: str) -> list[str]:
    package = name.split("/", maxsplit=1)[0]
    forbidden = _FORBIDDEN_IMPORTS.get(package, ())
    found: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            named = [f"{node.module}.{alias.name}" for alias in node.names]

            if node.module in _SHARED or _SHARED.issuperset(named):
                continue

            modules = [node.module, *named]
        elif isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        else:
            continue

        bad = [
            module
            for module in modules
            if any(
                module == root or module.startswith(f"{root}.") for root in forbidden
            )
        ]

        if bad:
            found.append(f"{name}:{node.lineno}: {package} imports {bad[0]}")

    return found


def _shape(tree: ast.Module, name: str) -> list[str]:
    found: list[str] = []

    if ast.get_docstring(tree) is not None:
        found.append(f"{name}:1: module docstring")

    for node in ast.walk(tree):
        if not isinstance(node, ast.Match):
            continue

        defaults = [
            case
            for case in node.cases
            if isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None
        ]

        if not defaults:
            found.append(f"{name}:{node.lineno}: match without a `case _:`")

        if name.startswith("commands/"):
            found.extend(
                f"{name}:{case.pattern.lineno}: `case _:` does the work of an action"
                for case in defaults
                if any(isinstance(part, ast.Await) for part in ast.walk(case))
            )

    return found


def _first_line(node: ast.stmt) -> int:
    decorators = getattr(node, "decorator_list", [])

    return min([node.lineno, *(entry.lineno for entry in decorators)])


def _is_isolated(node: ast.stmt) -> bool:
    return isinstance(node, _COMPOUND) or (node.end_lineno or 0) > node.lineno


def _is_docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _blocks(tree: ast.Module) -> Iterator[list[ast.stmt]]:
    """The blocks inside functions, each once."""

    functions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]

    seen: set[int] = set()

    for function in functions:
        for node in ast.walk(function):
            if id(node) in seen or isinstance(node, ast.ClassDef):
                continue

            seen.add(id(node))

            for field in ("body", "orelse", "finalbody"):
                block = getattr(node, field, None)

                if isinstance(block, list):
                    yield block


def _blank_lines(text: str, *, is_test: bool) -> tuple[list[int], list[int]]:
    """The lines after which a blank one is missing, and the blank ones too many."""

    lines = text.splitlines()
    missing: list[int] = []
    surplus: list[int] = []

    for block in _blocks(ast.parse(text)):
        for index, (above, below) in enumerate(pairwise(block)):
            end = above.end_lineno or above.lineno

            blank = [
                number
                for number in range(end + 1, _first_line(below))
                if lines[number - 1].strip() == ""
            ]

            is_apart = (
                _is_isolated(above)
                or _is_isolated(below)
                or isinstance(below, _JUMPS)
                or (index == 0 and _is_docstring(above))
            )

            if is_apart and not blank:
                missing.append(end)
            elif not is_apart and not is_test and not isinstance(above, _IMPORTS):
                surplus.extend(blank)

    return missing, surplus


def _spacing(path: Path, *, fix: bool) -> list[str]:
    name = path.relative_to(_ROOT).as_posix()
    text = path.read_text(encoding="utf-8")
    missing, surplus = _blank_lines(text, is_test=name.startswith("tests/"))

    if fix and (missing or surplus):
        lines = text.splitlines(keepends=True)

        for number in surplus:
            lines[number - 1] = ""

        for number in missing:
            lines[number - 1] += "\n"

        path.write_text("".join(lines), encoding="utf-8")

        return []

    return [
        *(f"{name}:{number}: blank line missing after this" for number in missing),
        *(f"{name}:{number}: blank line not needed" for number in surplus),
    ]


def main(*, fix: bool = False) -> int:
    problems: list[str] = []

    for path in sorted(_APP.rglob("*.py")):
        name = path.relative_to(_APP).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        problems.extend(_raises(tree, name))
        problems.extend(_log_messages(tree, name))
        problems.extend(_interfaces(tree, name))
        problems.extend(_imports(tree, name))
        problems.extend(_shape(tree, name))

    for folder in ("app", "scripts", "tests"):
        for path in sorted((_ROOT / folder).rglob("*.py")):
            problems.extend(_spacing(path, fix=fix))

    for problem in problems:
        print(problem)  # noqa: T201

    return 1 if problems else 0


if __name__ == "__main__":
    _parser = argparse.ArgumentParser()
    _parser.add_argument("--fix", action="store_true", help="mend the blank lines")
    sys.exit(main(fix=_parser.parse_args().fix))
