"""Reads log calls out of source text, so the contract can be compared with the
service and with the tests without running either.

`calls` lists every `logger.<level>(...)` call under a directory. `asserted` lists
which test passes which message to `logs.interface_record` or
`logs.interface_records`."""

import ast
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

_LEVELS = {
    "debug": "debug",
    "info": "info",
    "warning": "warning",
    "error": "error",
    "exception": "error",
    "critical": "critical",
}
_AT_LEAST_WARNING = frozenset({"warning", "error", "critical"})
_READERS = frozenset({"interface_record", "interface_records"})
# mutmut, when the tests are run under it, keeps every variant of a function beside the
# original, under a name that contains this text. Only the original is the service.
_MUTANT_MARK = "__mutmut_"


class Call(NamedTuple):
    logger: str
    level: str
    # None when the message is not a string constant.
    message: str | None
    # None when `extra` is not a dictionary with constant keys.
    fields: frozenset[str] | None
    traceback: bool
    where: str

    @property
    def is_anomaly(self) -> bool:
        return self.level in _AT_LEAST_WARNING


def _constant(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value

    return None


def _fields(call: ast.Call) -> frozenset[str] | None:
    extra = next((word.value for word in call.keywords if word.arg == "extra"), None)

    if extra is None:
        return frozenset()

    if not isinstance(extra, ast.Dict):
        return None

    names = [_constant(key) for key in extra.keys]

    if any(name is None for name in names):
        return None

    return frozenset(name for name in names if name is not None)


def _is_log_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _LEVELS
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "logger"
    )


def _without_mutants(node: ast.AST) -> Iterator[ast.AST]:
    """Like `ast.walk`, leaving out the functions the mutation tool added."""

    if (
        isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and _MUTANT_MARK in node.name
    ):
        return

    yield node

    for child in ast.iter_child_nodes(node):
        yield from _without_mutants(child)


def calls_in(source: str, *, logger: str, file: str) -> list[Call]:
    found: list[Call] = []

    for node in _without_mutants(ast.parse(source)):
        if not _is_log_call(node):
            continue

        assert isinstance(node, ast.Call)
        assert isinstance(node.func, ast.Attribute)

        found.append(
            Call(
                logger=logger,
                level=_LEVELS[node.func.attr],
                message=_constant(node.args[0]) if node.args else None,
                fields=_fields(node),
                traceback=node.func.attr == "exception",
                where=f"{file}:{node.lineno}",
            )
        )

    return found


def calls(package: Path) -> list[Call]:
    """Every log call of the package, in file and line order. `package` is the
    directory of the top-level package, whose name starts each logger name."""

    found: list[Call] = []

    for path in sorted(package.rglob("*.py")):
        relative = path.relative_to(package.parent)
        logger = ".".join(relative.with_suffix("").parts)

        found.extend(
            calls_in(
                path.read_text(encoding="utf-8"), logger=logger, file=str(relative)
            )
        )

    return found


def _module_strings(tree: ast.Module) -> dict[str, str]:
    """Module-level `NAME = "text"`, so a test may name its message once."""

    names: dict[str, str] = {}

    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            value = _constant(node.value)

            if isinstance(target, ast.Name) and value is not None:
                names[target.id] = value

    return names


def _messages_read(function: ast.AST, names: dict[str, str]) -> list[str]:
    read: list[str] = []

    for node in ast.walk(function):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _READERS
            and len(node.args) == 2
        ):
            continue

        argument = node.args[1]
        message = _constant(argument)

        if message is None and isinstance(argument, ast.Name):
            message = names.get(argument.id)

        if message is not None:
            read.append(message)

    return read


def asserted_in(source: str, *, file: str) -> dict[str, list[str]]:
    """Message to the ids of the tests in this source that read it."""

    tree = ast.parse(source)
    names = _module_strings(tree)
    found: dict[str, list[str]] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}::{child.name}")
            elif isinstance(
                child, ast.FunctionDef | ast.AsyncFunctionDef
            ) and child.name.startswith("test_"):
                for message in _messages_read(child, names):
                    found.setdefault(message, []).append(f"{prefix}::{child.name}")

    visit(tree, file)

    return found


def asserted(tests: Path) -> dict[str, list[str]]:
    """Message to the ids of the tests that read it, for every test file under
    `tests`. Ids are relative to the directory that holds `tests`."""

    found: dict[str, list[str]] = {}

    for path in sorted(tests.rglob("test_*.py")):
        relative = path.relative_to(tests.parent).as_posix()

        for message, ids in asserted_in(
            path.read_text(encoding="utf-8"), file=relative
        ).items():
            found.setdefault(message, []).extend(ids)

    return found
