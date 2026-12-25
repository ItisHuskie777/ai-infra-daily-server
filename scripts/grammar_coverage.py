"""Counts how much of each grammar the grammar-based tests use and writes
`reports/grammar-coverage.md` (`reports/` is not tracked).

    uv run --env-file tests/test.env python -m scripts.grammar_coverage

A grammar gives two kinds of obligation:

- **production**: one alternative of one rule, as Lark compiles the grammar. An
  optional part gives two productions (with and without it) and a repetition gives a
  helper rule with two. These are the choices the generator of Hypothesis draws from.
- **terminal alternative**: one alternative of one terminal, such as `"0001"` of
  `YEAR`. A terminal is used when one of its alternatives is.

The test files that use a grammar run once per Hypothesis profile in a process of
their own, with the generator wrapped so that every string it returns is written down
with the test that asked for it. These are the strings the tests draw on a normal run,
since the tests, the strategies and the profile are the same; a string is also written
down when Hypothesis drops the case afterwards. Each string is then parsed back with
its grammar. A production counts as
used by a string when some derivation of the string uses it. Where a grammar is
ambiguous this counts a production the generator did not choose; the string the test
received is the same either way. A terminal alternative counts when it matches the
whole text of a token of its terminal and no other alternative of that terminal does:
`123` is both a grouped number with no group and a plain one, and shows neither.

Hand-written inputs are read from the same tests: the `@example` values and the
parameter sets of every test in a class that also draws from the grammar. Those the
grammar accepts are counted apart.

The script exits with 1 when the `fast` profile and the hand-written inputs together
leave an obligation of any grammar unmet."""

import json
import os
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from hypothesis.extra.lark import LarkStrategy
from lark import Lark
from lark import Token
from lark import Tree
from lark.exceptions import UnexpectedInput
from lark.load_grammar import PrepareLiterals
from lark.load_grammar import TerminalTreeToPattern
from lark.parsers.earley_forest import PackedNode
from lark.parsers.earley_forest import SymbolNode
from lark.parsers.earley_forest import TokenNode

_ROOT = Path(__file__).resolve().parent.parent
_REPORT = _ROOT / "reports" / "grammar-coverage.md"
_USES_A_GRAMMAR = re.compile(r"from_lark|grammars import")
# The `ci` profile draws at random. A fixed seed makes its row reproducible; another
# seed gives another row.
_SEEDS = {"fast": None, "ci": 0}
_EMPTY = "(nothing)"


def _walk(forest: object) -> tuple[list[object], set[tuple[str, str]]]:
    """The rules and the tokens of every derivation in a parse forest, each node
    looked at once. The visitor of lark walks a shared node once per path to it, which
    for an ambiguous string is once per derivation."""

    rules: list[object] = []
    tokens: set[tuple[str, str]] = set()
    seen: set[int] = set()
    waiting = [forest]

    while waiting:
        node = waiting.pop()

        if node is None or id(node) in seen:
            continue

        seen.add(id(node))

        match node:
            case Token():
                tokens.add((node.type, str(node)))
            case TokenNode():
                waiting.append(node.token)
            case PackedNode():
                rules.append(node.rule)
                waiting.extend([node.left, node.right])
            case SymbolNode():
                waiting.extend(node.children)
            case _:
                pass

    return rules, tokens


@dataclass(frozen=True, slots=True)
class Reader:
    """A grammar prepared for counting: its obligations and a parser that returns
    every derivation of a string."""

    productions: tuple[str, ...]
    alternatives: tuple[str, ...]
    _parser: Lark
    _patterns: Mapping[str, tuple[str, re.Pattern[str]]]
    _terminal_of: Mapping[str, str]
    _rule_of: Mapping[str, str]

    def used(self, text: str) -> set[str] | None:
        """The obligations the string meets, or nothing when the grammar refuses it."""

        try:
            forest = self._parser.parse(text)
        except UnexpectedInput:
            # NOTE: lark has no call that answers "is this in the language" without
            # raising.
            return None

        rules, tokens = _walk(forest)
        found: set[str] = set()

        for rule in rules:
            origin = rule.origin.name  # type: ignore[attr-defined]

            if origin in self._terminal_of:
                continue

            names = [
                self._terminal_of.get(symbol.name) or self._rule_of[symbol.name]
                for symbol in rule.expansion  # type: ignore[attr-defined]
            ]

            found.add(_production_label(self._rule_of[origin], names))

        for name, token in tokens:
            terminal = self._terminal_of[name]

            matching = [
                label
                for label, (owner, pattern) in self._patterns.items()
                if owner == terminal and pattern.fullmatch(token) is not None
            ]

            if len(matching) == 1:
                found.add(matching[0])

        return found

    def terminals(self) -> list[str]:
        return sorted({terminal for terminal, _ in self._patterns.values()})

    def terminals_used(self, found: set[str]) -> list[str]:
        return sorted(
            {
                terminal
                for label, (terminal, _) in self._patterns.items()
                if label in found
            }
        )


def _production_label(origin: str, names: Sequence[str]) -> str:
    return f"{origin}: {' '.join(names) or _EMPTY}"


def _source_of(expansion: Tree[Token]) -> str:
    """The alternative as the grammar spells it, near enough to find it there."""

    tokens = expansion.scan_values(lambda value: isinstance(value, Token))

    return " ".join(str(token) for token in tokens)


def _alternatives(grammar: Lark, start: str) -> dict[str, tuple[str, str]]:
    """Label of each terminal alternative, with its terminal and regular expression."""

    terminals, _, _ = grammar.grammar.compile([start], ())
    defined = dict(grammar.grammar.term_defs)
    to_pattern = PrepareLiterals() * TerminalTreeToPattern()
    found: dict[str, tuple[str, str]] = {}

    for terminal in terminals:
        tree = defined.get(terminal.name, (None, 0))[0]

        if tree is None:
            # A text written inside a rule, which lark names itself.
            label = f"{terminal.name}: {json.dumps(terminal.pattern.value)}"
            found[label] = (terminal.name, terminal.pattern.to_regexp())

            continue

        for expansion in tree.children:
            # The transformer rewrites the tree it is given, so the label comes first.
            label = f"{terminal.name}: {_source_of(expansion)}"
            pattern = to_pattern.transform(Tree("expansions", [expansion]))
            found[label] = (terminal.name, pattern.to_regexp())

    return found


def create_reader(source: str, start: str = "start") -> Reader:
    """Builds a parser of the same language in which every terminal alternative is a
    terminal of its own.

    lark joins the alternatives of a terminal into one regular expression, and a
    regular expression takes the first alternative that matches, not the longest. With
    `SEGMENT: /[a-z]{1,6}/ | /[a-z]{1,3} /` the text `x ` is never one token, so
    lark's own parser refuses strings that the grammar as written derives. The parser
    built here asks for each alternative apart and accepts them. `%ignore` is not
    carried over; no grammar of the tests uses it."""

    grammar = Lark(source, start=start)
    _, rules, _ = grammar.grammar.compile([start], ())
    alternatives = _alternatives(grammar, start)
    terminal_of: dict[str, str] = {}
    by_terminal: dict[str, list[str]] = defaultdict(list)
    lines: list[str] = []

    for index, (terminal, expression) in enumerate(alternatives.values()):
        name = f"T{index}"
        terminal_of[name] = terminal
        terminal_of[_wrapper(terminal)] = terminal
        by_terminal[terminal].append(name)
        lines.append(f"{name}: /{_written(expression)}/")

    lines.extend(
        f"{_wrapper(terminal)}: {' | '.join(names)}"
        for terminal, names in by_terminal.items()
    )

    rule_of = {
        name: f"r{index}"
        for index, name in enumerate(sorted({rule.origin.name for rule in rules}))
    }

    written = {**rule_of, **{name: _wrapper(name) for name in by_terminal}}
    productions: set[str] = set()
    bodies: dict[str, list[str]] = defaultdict(list)

    for rule in rules:
        names = [symbol.name for symbol in rule.expansion]
        productions.add(_production_label(rule.origin.name, names))

        bodies[rule_of[rule.origin.name]].append(
            " ".join(written[name] for name in names)
        )

    lines.extend(f"{name}: {' | '.join(found)}" for name, found in bodies.items())

    return Reader(
        productions=tuple(sorted(productions)),
        alternatives=tuple(alternatives),
        _parser=Lark(
            "\n".join(lines),
            start=rule_of[start],
            ambiguity="forest",
            lexer="dynamic_complete",
        ),
        _patterns={
            label: (terminal, re.compile(expression))
            for label, (terminal, expression) in alternatives.items()
        },
        _terminal_of=terminal_of,
        _rule_of={written: name for name, written in rule_of.items()},
    )


def _written(expression: str) -> str:
    """A regular expression as a grammar file spells it between two slashes."""

    slashed = re.sub(r"(?<!\\)/", r"\/", expression)

    return slashed.replace("\n", r"\n").replace("\t", r"\t")


def _wrapper(terminal: str) -> str:
    """Name of the rule that stands for a terminal in the rewritten grammar."""

    return f"one_of_{terminal.lower().strip('_')}"


def coverage(reader: Reader, texts: Iterable[str]) -> tuple[set[str], int]:
    """The obligations met by the strings, and how many of them the grammar accepts."""

    found: set[str] = set()
    accepted = 0

    for text in set(texts):
        used = reader.used(text)

        if used is not None:
            found |= used
            accepted += 1

    return found, accepted


class _Recorder:
    """A pytest plugin that writes down every string a grammar generates, the grammar
    it came from and the hand-written inputs of the same tests."""

    def __init__(self) -> None:
        self.current = ""
        self.grammars: dict[int, tuple[Lark, str]] = {}
        self.drawn: list[tuple[int, str, str]] = []
        self.written: dict[str, list[str]] = defaultdict(list)

    def patch(self) -> None:
        recorder = self
        construct = LarkStrategy.__init__
        draw = LarkStrategy.do_draw

        def construct_and_note(
            strategy: LarkStrategy, grammar: Lark, start: str | None, *rest: object
        ) -> None:
            construct(strategy, grammar, start, *rest)  # type: ignore[arg-type]
            recorder.grammars[id(strategy)] = (grammar, start or "start")

        def draw_and_note(strategy: LarkStrategy, data: object) -> str:
            text = draw(strategy, data)  # type: ignore[arg-type]
            recorder.drawn.append((id(strategy), recorder.current, text))

            return text

        # NOTE: Hypothesis offers no hook on what a strategy returns, and mapping the
        # strategies would mean editing the tests that are being measured.
        LarkStrategy.__init__ = construct_and_note  # type: ignore[method-assign,assignment]
        LarkStrategy.do_draw = draw_and_note  # type: ignore[method-assign,assignment]

    def pytest_itemcollected(self, item: pytest.Item) -> None:
        values: list[object] = []
        callspec = getattr(item, "callspec", None)

        if callspec is not None:
            values.extend(callspec.params.values())

        function = getattr(item, "obj", None)

        for explicit in getattr(function, "hypothesis_explicit_examples", []):
            values.extend(explicit.kwargs.values())

        self.written[item.nodeid].extend(_strings(values))

    def pytest_runtest_setup(self, item: pytest.Item) -> None:
        self.current = item.nodeid

    def names(self) -> dict[int, str]:
        """`tests/unit/sources/grammars.py::URL` for each grammar a module holds."""

        found: dict[int, str] = {}

        for module in list(sys.modules.values()):
            path = getattr(module, "__file__", None)

            if path is None or not getattr(module, "__name__", "").startswith("tests."):
                continue

            for name, value in vars(module).items():
                if isinstance(value, Lark):
                    relative = Path(path).resolve().relative_to(_ROOT)
                    found.setdefault(id(value), f"{relative}::{name}")

        return found

    def result(self) -> dict[str, object]:
        names = self.names()
        grammars: dict[str, dict[str, object]] = {}

        for strategy, test, text in self.drawn:
            grammar, start = self.grammars[strategy]
            name = names.get(id(grammar), "unnamed")
            key = name if start == "start" else f"{name} from {start}"

            entry = grammars.setdefault(
                key, {"source": grammar.source_grammar, "start": start, "drawn": {}}
            )

            drawn: dict[str, list[str]] = entry["drawn"]  # type: ignore[assignment]
            drawn.setdefault(test, []).append(text)

        return {"grammars": grammars, "written": self.written}


def _strings(values: Iterable[object]) -> list[str]:
    found: list[str] = []

    for value in values:
        if isinstance(value, str):
            found.append(value)
        elif isinstance(value, tuple | list):
            found.extend(_strings(value))

    return found


def _test_files() -> list[str]:
    """The test files that build a strategy from a grammar or import one."""

    return sorted(
        str(path.relative_to(_ROOT))
        for path in (_ROOT / "tests").rglob("test_*.py")
        if _USES_A_GRAMMAR.search(path.read_text(encoding="utf-8")) is not None
    )


def record(path: Path, seed: str) -> int:
    """Runs the tests in this process and writes what the grammars generated."""

    recorder = _Recorder()
    recorder.patch()
    arguments = [*_test_files(), "-q", "-p", "no:cacheprovider", "-m", "not slow"]

    if seed != "":
        arguments.append(f"--hypothesis-seed={seed}")

    status = pytest.main(arguments, plugins=[recorder])
    path.write_text(json.dumps(recorder.result()), encoding="utf-8")

    return int(status)


def _measure(profile: str) -> dict[str, object]:
    seed = _SEEDS[profile]

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "drawn.json"

        subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.grammar_coverage",
                "record",
                str(path),
                "" if seed is None else str(seed),
            ],
            cwd=_ROOT,
            env={**os.environ, "HYPOTHESIS_PROFILE": profile},
            check=False,
            capture_output=True,
        )

        loaded: dict[str, object] = json.loads(path.read_text(encoding="utf-8"))

    return loaded


def _class_of(test: str) -> str:
    """`file::Class` of `file::Class::test[case]`; the file for a plain function."""

    parts = test.split("::")

    return "::".join(parts[:2]) if len(parts) > 2 else parts[0]


def written_for(tests: Iterable[str], written: dict[str, list[str]]) -> list[str]:
    classes = {_class_of(test) for test in tests}

    return [
        text
        for test, texts in written.items()
        if _class_of(test) in classes
        for text in texts
    ]


def _listing(labels: Iterable[str]) -> str:
    return ", ".join(f"`{label}`" for label in labels) or "none"


def _report(measured: dict[str, dict[str, object]]) -> tuple[list[str], bool]:
    lines = [
        "# How much of each grammar the tests use",
        "",
        "Written by `scripts/grammar_coverage.py`; its docstring says what is counted",
        "and how. A production is one alternative of one rule after lark has",
        "compiled the grammar. The `fast` profile draws 50 cases per test and the same",
        "ones on every run. The `ci` profile draws 200 at random; its rows are one run",
        f"with `--hypothesis-seed={_SEEDS['ci']}`. With one seed, tests that share a",
        "strategy draw many of the same strings, so the row understates what a run",
        "without a seed reaches over all tests of a grammar.",
        "",
        "Strings counts different strings. The rows by hand count the `@example`",
        "values and parameter sets of the test classes that draw from the grammar,",
        "where the grammar accepts them.",
        "",
        "| Grammar | Inputs | Strings | Productions | Used | Terminals | Used | "
        "Terminal alternatives | Used |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    details: list[str] = []
    unmet = False
    fast_grammars: dict[str, dict[str, object]] = measured["fast"]["grammars"]  # type: ignore[assignment]

    for name in sorted(fast_grammars):
        reader = create_reader(
            str(fast_grammars[name]["source"]), str(fast_grammars[name]["start"])
        )

        everything = {*reader.productions, *reader.alternatives}
        details.extend([f"## `{name}`", ""])

        for profile, result in measured.items():
            grammars: dict[str, dict[str, dict[str, list[str]]]] = result["grammars"]  # type: ignore[assignment]
            written: dict[str, list[str]] = result["written"]  # type: ignore[assignment]
            drawn = grammars.get(name, {"drawn": {}})["drawn"]
            texts = [text for found in drawn.values() for text in found]
            found, _ = coverage(reader, texts)
            by_hand, accepted = coverage(reader, written_for(drawn, written))

            lines.append(
                _row(
                    reader,
                    found,
                    name=name,
                    profile=f"{profile}; tests: {len(drawn)}",
                    strings=len(set(texts)),
                )
            )

            lost = sorted(everything - found)
            open_ = sorted(everything - found - by_hand)

            per_test = {
                test: len(coverage(reader, found_here)[0])
                for test, found_here in drawn.items()
            }

            weakest = min(per_test, key=lambda test: per_test[test], default="")

            details.extend(
                [
                    f"Profile `{profile}`: never generated: {_listing(lost)}.",
                    "",
                    f"Of these, no hand-written input uses: {_listing(open_)}.",
                    "",
                ]
            )

            if weakest != "":
                details.extend(
                    [
                        f"The test whose generated strings used least met "
                        f"{per_test[weakest]} of {len(everything)} obligations: "
                        f"`{weakest}`.",
                        "",
                    ]
                )

            if profile == "fast":
                lines.append(
                    _row(
                        reader, by_hand, name=name, profile="by hand", strings=accepted
                    )
                )

                lines.append(
                    _row(
                        reader,
                        found | by_hand,
                        name=name,
                        profile="fast and by hand",
                        strings=len(set(texts)) + accepted,
                    )
                )

                unmet = unmet or bool(open_)

    return [*lines, "", *details], unmet


def _row(
    reader: Reader, found: set[str], *, name: str, profile: str, strings: int
) -> str:
    productions = set(reader.productions)
    alternatives = set(reader.alternatives)

    return (
        f"| `{name.rsplit('/', 1)[-1]}` | {profile} | {strings} | "
        f"{len(productions)} | {len(productions & found)} | "
        f"{len(reader.terminals())} | {len(reader.terminals_used(found))} | "
        f"{len(alternatives)} | {len(alternatives & found)} |"
    )


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "record":
        return record(Path(sys.argv[2]), sys.argv[3])

    measured = {profile: _measure(profile) for profile in _SEEDS}
    lines, unmet = _report(measured)
    _REPORT.parent.mkdir(parents=True, exist_ok=True)
    _REPORT.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")

    if unmet:
        # The CI log is where a failed gate is read first.
        print("Obligations met neither by the fast profile nor by hand.")  # noqa: T201

    return 1 if unmet else 0


if __name__ == "__main__":
    sys.exit(main())
