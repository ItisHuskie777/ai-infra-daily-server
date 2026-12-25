"""The counting of `scripts/grammar_coverage.py`, on a grammar small enough to count
by hand: three rules, one option, one repetition, and a terminal whose two alternatives
overlap."""

from scripts import grammar_coverage

_TINY = r"""
    start: greeting NAME+ MARK?
    greeting: "hello" | "bye"
    NAME: /[a-z]{1,2}/ | /[a-z]+!/
    MARK: "?"
"""
_PRODUCTIONS = {
    "start: greeting __start_plus_0",
    "start: greeting __start_plus_0 MARK",
    "__start_plus_0: NAME",
    "__start_plus_0: __start_plus_0 NAME",
    "greeting: HELLO",
    "greeting: BYE",
}
_ALTERNATIVES = {
    "NAME: /[a-z]{1,2}/",
    "NAME: /[a-z]+!/",
    'MARK: "?"',
    'HELLO: "hello"',
    'BYE: "bye"',
}


def test_an_option_and_a_repetition_give_two_productions_each() -> None:
    reader = grammar_coverage.create_reader(_TINY)

    assert set(reader.productions) == _PRODUCTIONS


def test_every_alternative_of_every_terminal_is_an_obligation() -> None:
    reader = grammar_coverage.create_reader(_TINY)

    assert set(reader.alternatives) == _ALTERNATIVES
    assert reader.terminals() == ["BYE", "HELLO", "MARK", "NAME"]


def test_a_string_uses_the_productions_of_its_derivation_and_no_other() -> None:
    reader = grammar_coverage.create_reader(_TINY)

    assert reader.used("helloa") == {
        "start: greeting __start_plus_0",
        "__start_plus_0: NAME",
        "greeting: HELLO",
        'HELLO: "hello"',
        "NAME: /[a-z]{1,2}/",
    }


def test_a_string_the_grammar_refuses_uses_nothing() -> None:
    reader = grammar_coverage.create_reader(_TINY)

    assert reader.used("hello") is None
    assert reader.used("good day") is None


def test_every_derivation_of_an_ambiguous_string_is_counted() -> None:
    reader = grammar_coverage.create_reader(_TINY)

    # `abcd` is two names of two letters, and also `a`, `bc`, `d` and others.
    used = reader.used("byeabcd")

    assert used is not None
    assert "__start_plus_0: __start_plus_0 NAME" in used


def test_a_token_that_two_alternatives_match_shows_neither() -> None:
    overlapping = "start: N\nN: /[0-9]{1,3}(,[0-9]{3})*/ | /[0-9]{1,6}/\n"
    reader = grammar_coverage.create_reader(overlapping)
    grouped, plain = reader.alternatives

    assert reader.used("123") == {"start: N"}
    assert reader.used("1,234") == {"start: N", grouped}
    assert reader.used("1234") == {"start: N", plain}


def test_the_parser_accepts_what_the_first_match_of_a_terminal_would_refuse() -> None:
    reader = grammar_coverage.create_reader(
        'start: "/" SEGMENT "/"\nSEGMENT: /[a-z]{1,3}/ | /[a-z] /\n'
    )

    assert reader.used("/x /") == {
        "start: SLASH SEGMENT SLASH",
        'SLASH: "/"',
        "SEGMENT: /[a-z] /",
    }


def test_coverage_adds_up_over_strings_and_counts_the_accepted_ones_once() -> None:
    reader = grammar_coverage.create_reader(_TINY)

    found, accepted = grammar_coverage.coverage(
        reader, ["helloa", "helloa", "byeab?", "byex!", "nothing"]
    )

    assert accepted == 3
    assert found == _PRODUCTIONS | _ALTERNATIVES


def test_hand_written_inputs_are_those_of_the_classes_that_draw_from_the_grammar() -> (
    None
):
    written = {
        "tests/a.py::TestOne::test_examples[x]": ["one"],
        "tests/a.py::TestTwo::test_examples[y]": ["two"],
        "tests/b.py::test_plain": ["three"],
    }

    assert grammar_coverage.written_for(
        ["tests/a.py::TestOne::test_generated", "tests/b.py::test_other"], written
    ) == ["one", "three"]
