"""Reads the test code for faults that make a test worth less than it looks.

    uv run python scripts/test_smells.py
    uv run python scripts/test_smells.py --executed reports/tests-coverage.json

A review reads the tests only where it happens to open them. This script reads all
of them for seven faults that can be decided from the syntax tree. The names follow
van Deursen and others, "Refactoring Test Code" (2001), and Meszaros, *xUnit Test
Patterns* (2007), where they have one.

- **no-assertion**: a test that asserts nothing and calls nothing that asserts. It
  passes whenever the code does not raise.
- **conditional-assertion**: an assertion under an `if` with no `else`. When the
  condition is false the test checks nothing and still passes.
- **cannot-fail**: `assert True`, a comparison of an expression with itself, or an
  assertion on a tuple, which is always true.
- **broad-raises**: `pytest.raises(Exception)`. Any fault in the test's own set-up
  satisfies it.
- **sleeping**: a real sleep. The test is slow and depends on the machine.
- **shadowed**: two tests with one name in the same class or module. Python keeps the
  second, and the first never runs.
- **loose-xfail**: an expected failure that is not strict, so the test may start
  passing without anyone being told.

A finding whose line, or the line above it, carries `# smell: <reason>` is left alone
and counted, so an exception has to be written down where it is made.

An assertion under an `if` is often right: a property that holds for some of the
generated cases is an implication. It is right only while some case meets the
condition. With `--executed` the script reads a coverage report of the test code and
adds an eighth fault, which no comment excuses:

- **never-true**: an assertion under an `if` that no run of the test reached. The
  test passes and checks nothing."""

import ast
import io
import json
import sys
import tokenize
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_RAISING = {"raises", "warns", "fail", "deprecated_call"}
_SLEEPS = {("time", "sleep"), ("asyncio", "sleep")}
_BROAD = {"Exception", "BaseException"}

type Function = ast.FunctionDef | ast.AsyncFunctionDef
type Finding = tuple[str, int, str, str]


def _functions(tree: ast.AST) -> list[Function]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]


def _called(node: ast.AST) -> set[str]:
    """The last name of everything the node calls: `walk` for `await drivers.walk()`."""

    names: set[str] = set()

    for call in ast.walk(node):
        if not isinstance(call, ast.Call):
            continue

        if isinstance(call.func, ast.Name):
            names.add(call.func.id)
        elif isinstance(call.func, ast.Attribute):
            names.add(call.func.attr)

    return names


def _asserts_itself(node: ast.AST) -> bool:
    return any(isinstance(inner, ast.Assert) for inner in ast.walk(node)) or bool(
        _called(node) & _RAISING
    )


def asserting_functions(trees: list[ast.AST]) -> set[str]:
    """The names of the functions that assert, directly or through a function that
    does. Calls are matched by name alone, which is generous: a helper is taken to
    assert when any function of that name does."""

    functions = [function for tree in trees for function in _functions(tree)]
    known = {function.name for function in functions if _asserts_itself(function)}
    grown = True

    while grown:
        grown = False

        for function in functions:
            if function.name not in known and _called(function) & known:
                known.add(function.name)
                grown = True

    return known


def _is_test(function: Function) -> bool:
    return function.name.startswith("test_")


def _same(left: ast.expr, right: ast.expr) -> bool:
    return ast.dump(left) == ast.dump(right)


def _cannot_fail(test: ast.expr) -> bool:
    if isinstance(test, ast.Constant):
        return bool(test.value)

    if isinstance(test, ast.Tuple):
        return len(test.elts) > 0

    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
        return any(_cannot_fail(value) for value in test.values)

    return (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq | ast.Is | ast.LtE | ast.GtE)
        and _same(test.left, test.comparators[0])
        # Two calls with one text are two results: `f(x) == f(x)` tests determinism.
        and not any(isinstance(inner, ast.Call) for inner in ast.walk(test.left))
    )


def _guards(function: Function) -> list[ast.If]:
    """The `if` statements without `else` whose body asserts. An `if` inside a loop
    over generated cases is the same fault: the cases that fail the condition are not
    checked."""

    return [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.If)
        and len(node.orelse) == 0
        and any(_asserts_itself(inner) for inner in node.body)
    ]


def never_true(path: str, source: str, executed: set[int]) -> list[Finding]:
    """The guarded assertions of the file whose body no test run executed."""

    return sorted(
        (path, guard.lineno, "never-true", function.name)
        for function in _functions(ast.parse(source))
        if _is_test(function)
        for guard in _guards(function)
        if guard.body[0].lineno not in executed
    )


def _keyword_is_true(call: ast.Call, name: str) -> bool:
    return any(
        keyword.arg == name
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value is True
        for keyword in call.keywords
    )


def _is_mark(node: ast.expr, name: str) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == name


def _shadowed(path: str, tree: ast.Module) -> list[Finding]:
    found: list[Finding] = []

    for scope in [tree, *(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef))]:
        seen: set[str] = set()

        for node in ast.iter_child_nodes(scope):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue

            if _is_test(node) and node.name in seen:
                found.append((path, node.lineno, "shadowed", node.name))

            seen.add(node.name)

    return found


def _is_real_sleep(call: ast.Call) -> bool:
    function = call.func

    waits_for_nothing = (
        len(call.args) == 1
        and isinstance(call.args[0], ast.Constant)
        and call.args[0].value == 0
    )

    return (
        isinstance(function, ast.Attribute)
        and isinstance(function.value, ast.Name)
        and (function.value.id, function.attr) in _SLEEPS
        and not waits_for_nothing
    )


def _in_calls(path: str, tree: ast.Module) -> list[Finding]:
    found: list[Finding] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue

        if _is_real_sleep(node):
            found.append((path, node.lineno, "sleeping", ast.unparse(node)))

        if _is_mark(node.func, "raises") and any(
            isinstance(argument, ast.Name) and argument.id in _BROAD
            for argument in node.args[:1]
        ):
            found.append((path, node.lineno, "broad-raises", ast.unparse(node.args[0])))

        if _is_mark(node.func, "xfail") and not _keyword_is_true(node, "strict"):
            found.append((path, node.lineno, "loose-xfail", "strict is not True"))

    return found


def smells(path: str, source: str, asserting: set[str]) -> list[Finding]:
    """Every finding in one file as (path, line, smell, what)."""

    tree = ast.parse(source)
    found = [*_shadowed(path, tree), *_in_calls(path, tree)]

    for function in _functions(tree):
        if not _is_test(function):
            continue

        if not _asserts_itself(function) and not (_called(function) & asserting):
            found.append((path, function.lineno, "no-assertion", function.name))

        found.extend(
            (path, guard.lineno, "conditional-assertion", function.name)
            for guard in _guards(function)
        )

    found.extend(
        (path, node.lineno, "cannot-fail", ast.unparse(node.test))
        for node in ast.walk(tree)
        if isinstance(node, ast.Assert) and _cannot_fail(node.test)
    )

    lines = ["", *source.splitlines()]

    kept = [
        finding
        for finding in found
        if "# smell:" not in lines[finding[1]]
        and "# smell:" not in lines[finding[1] - 1]
    ]

    return sorted(set(kept), key=lambda finding: (finding[1], finding[2]))


def excused(source: str) -> int:
    """The number of comments that write an exception down. Only comments count: the
    same words inside a string are test data."""

    reader = io.StringIO(source).readline

    return sum(
        token.type == tokenize.COMMENT and token.string.startswith("# smell:")
        for token in tokenize.generate_tokens(reader)
    )


def main() -> int:
    files = sorted((_ROOT / "tests").rglob("*.py"))
    sources = {path: path.read_text(encoding="utf-8") for path in files}
    asserting = asserting_functions([ast.parse(text) for text in sources.values()])
    found: list[Finding] = []
    written_down = 0
    coverage: dict[str, dict[str, list[int]]] = {}

    if sys.argv[1:2] == ["--executed"]:
        coverage = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))["files"]

    for path, text in sources.items():
        name = str(path.relative_to(_ROOT))
        found.extend(smells(name, text, asserting))
        written_down += excused(text)

        if name in coverage:
            found.extend(never_true(name, text, set(coverage[name]["executed_lines"])))

    for path_text, line, smell, what in found:
        sys.stdout.write(f"{path_text}:{line}: {smell}: {what}\n")

    tests = sum(
        _is_test(function)
        for text in sources.values()
        for function in _functions(ast.parse(text))
    )

    sys.stderr.write(
        f"{tests} test functions in {len(files)} files: {len(found)} findings, "
        f"{written_down} exceptions written down.\n"
    )

    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
