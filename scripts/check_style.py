"""Checks four rules of the project style guide that ruff and mypy do not know.

    uv run python scripts/check_style.py

1. An expected failure is returned as a value. A `raise` that names an exception is
   allowed only where a framework demands it, and each such place is listed in
   `_RAISES_ALLOWED` with its reason. A bare `raise` that passes an exception on is
   always allowed.
2. A log call has a constant message; the values go in `extra`. A message built with an
   f-string or `%` cannot be selected by a test or grouped by a log tool.
3. An `Implements*` class is abstract.
4. Imports point inward: the pipeline, the sources and the repositories do not import
   the API or the command line, and the repositories do not import the pipeline.

The style guide itself is not in this repository, so the rules are restated here."""

import ast
import sys
from pathlib import Path

_APP = Path(__file__).resolve().parent.parent / "app"
_LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical"}
_RAISES_ALLOWED = {
    ("api/auth.py", "require_owner"): "FastAPI rejects a request by HTTPException",
    ("commands/admin.py", "_actor"): "argparse rejects a value by ArgumentTypeError",
}
_FORBIDDEN_IMPORTS = {
    "pipeline": ("app.api", "app.cli", "app.commands"),
    "sources": ("app.api", "app.cli", "app.commands"),
    "repositories": (
        "app.api",
        "app.cli",
        "app.commands",
        "app.pipeline",
        "app.sources",
    ),
    "adapters": (
        "app.api",
        "app.cli",
        "app.commands",
        "app.pipeline",
        "app.repositories",
    ),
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
            modules = [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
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


def main() -> int:
    problems: list[str] = []

    for path in sorted(_APP.rglob("*.py")):
        name = path.relative_to(_APP).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        problems.extend(_raises(tree, name))
        problems.extend(_log_messages(tree, name))
        problems.extend(_interfaces(tree, name))
        problems.extend(_imports(tree, name))

    for problem in problems:
        print(problem)  # noqa: T201

    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
