"""The reader of the test code is itself a check that gates a merge, so each fault it
looks for is shown to be found, and code without the fault is shown to pass."""

import ast

import pytest

from scripts.test_smells import asserting_functions
from scripts.test_smells import excused
from scripts.test_smells import never_true
from scripts.test_smells import smells


def _found(source: str) -> list[tuple[int, str]]:
    asserting = asserting_functions([ast.parse(source)])

    return [(line, smell) for _, line, smell, _ in smells("t.py", source, asserting)]


class TestNoAssertion:
    def test_a_test_that_only_calls_the_code_is_found(self) -> None:
        assert _found("def test_it():\n    run()\n") == [(1, "no-assertion")]

    def test_an_assert_is_enough(self) -> None:
        assert _found("def test_it():\n    assert run() == 1\n") == []

    def test_expecting_an_exception_is_an_assertion(self) -> None:
        source = "def test_it():\n    with pytest.raises(ValueError):\n        run()\n"

        assert _found(source) == []

    def test_a_helper_that_asserts_counts_through_any_number_of_calls(self) -> None:
        source = (
            "def check(x):\n    assert x\n\n"
            "async def walk(x):\n    check(x)\n\n"
            "async def test_it():\n    await drivers.walk(1)\n"
        )

        assert _found(source) == []

    def test_a_helper_that_asserts_nothing_does_not_count(self) -> None:
        source = "def build(x):\n    return x\n\ndef test_it():\n    build(1)\n"

        assert _found(source) == [(4, "no-assertion")]

    def test_a_function_that_is_not_a_test_is_left_alone(self) -> None:
        assert _found("def helper():\n    run()\n") == []


class TestConditionalAssertion:
    def test_an_assert_under_an_if_without_else_is_found(self) -> None:
        source = "def test_it():\n    if ready():\n        assert run()\n"

        assert _found(source) == [(2, "conditional-assertion")]

    def test_an_if_with_an_else_checks_every_case(self) -> None:
        source = (
            "def test_it():\n    if ready():\n        assert run()\n"
            "    else:\n        assert not run()\n"
        )

        assert _found(source) == []

    def test_the_last_branch_of_a_chain_without_else_is_found(self) -> None:
        source = (
            "def test_it():\n    if a():\n        assert run()\n"
            "    elif b():\n        assert not run()\n"
        )

        assert _found(source) == [(4, "conditional-assertion")]

    def test_an_if_that_asserts_nothing_is_set_up_and_is_left_alone(self) -> None:
        source = "def test_it():\n    if slow():\n        prepare()\n    assert run()\n"

        assert _found(source) == []


class TestCannotFail:
    @pytest.mark.parametrize(
        "condition",
        [
            "True",
            "1",
            "(run(), 'message')",
            "x == x",
            "x.size >= x.size",
            "x is x",
            "run() or True",
        ],
    )
    def test_an_assertion_that_is_always_true_is_found(self, condition: str) -> None:
        assert _found(f"def test_it():\n    assert {condition}\n") == [
            (2, "cannot-fail")
        ]

    @pytest.mark.parametrize(
        "condition",
        [
            "run()",
            "run() == 1",
            "x is not x",
            "a() or b()",
            "()",
            "x < x",
            # Two calls are two results: this is how a test asks for determinism.
            "run() == run()",
            "await run(x) == await run(x)",
        ],
    )
    def test_an_assertion_that_can_fail_is_left_alone(self, condition: str) -> None:
        assert _found(f"def test_it():\n    assert {condition}\n") == []


class TestCalls:
    @pytest.mark.parametrize("broad", ["Exception", "BaseException"])
    def test_expecting_any_exception_is_found(self, broad: str) -> None:
        source = f"def test_it():\n    with pytest.raises({broad}):\n        run()\n"

        assert _found(source) == [(2, "broad-raises")]

    @pytest.mark.parametrize("call", ["time.sleep(0.1)", "asyncio.sleep(delay)"])
    def test_a_real_sleep_is_found(self, call: str) -> None:
        assert _found(f"def test_it():\n    {call}\n    assert run()\n") == [
            (2, "sleeping")
        ]

    def test_giving_up_the_turn_is_no_sleep(self) -> None:
        assert _found("def test_it():\n    asyncio.sleep(0)\n    assert run()\n") == []

    def test_an_expected_failure_that_is_not_strict_is_found(self) -> None:
        source = "@pytest.mark.xfail(reason='d')\ndef test_it():\n    assert run()\n"

        assert _found(source) == [(1, "loose-xfail")]

    def test_a_strict_expected_failure_is_left_alone(self) -> None:
        source = (
            "@pytest.mark.xfail(strict=True, reason='d')\n"
            "def test_it():\n    assert run()\n"
        )

        assert _found(source) == []


class TestShadowed:
    def test_the_second_test_of_one_name_in_a_module_is_found(self) -> None:
        source = "def test_it():\n    assert a()\n\ndef test_it():\n    assert b()\n"

        assert _found(source) == [(4, "shadowed")]

    def test_the_second_test_of_one_name_in_a_class_is_found(self) -> None:
        source = (
            "class TestA:\n    def test_it(self):\n        assert a()\n\n"
            "    def test_it(self):\n        assert b()\n"
        )

        assert _found(source) == [(5, "shadowed")]

    def test_one_name_in_two_classes_is_two_tests(self) -> None:
        source = (
            "class TestA:\n    def test_it(self):\n        assert a()\n\n"
            "class TestB:\n    def test_it(self):\n        assert b()\n"
        )

        assert _found(source) == []


class TestWrittenDown:
    def test_a_reason_on_the_line_excuses_the_finding(self) -> None:
        source = (
            "def test_it():\n    time.sleep(1)  # smell: a real clock\n    assert a()\n"
        )

        assert _found(source) == []
        assert excused(source) == 1

    def test_a_reason_on_the_line_above_excuses_it_too(self) -> None:
        source = (
            "def test_it():\n    # smell: an implication\n"
            "    if ready():\n        assert run()\n"
        )

        assert _found(source) == []

    def test_a_reason_two_lines_above_does_not(self) -> None:
        source = (
            "def test_it():\n    # smell: an implication\n    x = 1\n"
            "    if ready():\n        assert run()\n"
        )

        assert _found(source) == [(4, "conditional-assertion")]


class TestNeverTrue:
    _SOURCE = (
        "def test_it():\n    # smell: an implication\n"
        "    if ready():\n        assert run()\n    assert other()\n"
    )

    def test_a_guarded_assertion_that_no_run_reached_is_found(self) -> None:
        assert never_true("t.py", self._SOURCE, {1, 3, 5}) == [
            ("t.py", 3, "never-true", "test_it")
        ]

    def test_a_guarded_assertion_that_ran_is_left_alone(self) -> None:
        assert never_true("t.py", self._SOURCE, {1, 3, 4, 5}) == []

    def test_a_written_reason_does_not_excuse_it(self) -> None:
        assert _found(self._SOURCE) == []
        assert never_true("t.py", self._SOURCE, set()) != []
