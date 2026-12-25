"""The style checker is a test tool, so it is tested: each rule must report a small
piece of code that breaks it and accept one that follows it."""

import ast

import pytest

from scripts import check_style


def _tree(source: str) -> ast.Module:
    return ast.parse(source)


class TestRaises:
    def test_a_named_raise_is_reported(self) -> None:
        tree = _tree("def load():\n    raise ValueError('no')\n")

        assert check_style._raises(tree, "pipeline/x.py") == [
            "pipeline/x.py:2: raise in load()"
        ]

    def test_passing_an_exception_on_is_allowed(self) -> None:
        tree = _tree(
            "def load():\n    try:\n        work()\n    except Exception:\n"
            "        raise\n"
        )

        assert check_style._raises(tree, "pipeline/x.py") == []

    def test_the_allow_list_names_one_function_of_one_file(self) -> None:
        tree = _tree("def require_owner():\n    raise HTTPException(401)\n")

        assert check_style._raises(tree, "api/auth.py") == []
        assert check_style._raises(tree, "api/routes.py") != []


class TestLogMessages:
    def test_a_constant_message_is_accepted(self) -> None:
        tree = _tree("logger.info('Digest sent.', extra={'id': digest_id})\n")

        assert check_style._log_messages(tree, "x.py") == []

    def test_an_f_string_message_is_reported(self) -> None:
        tree = _tree("logger.info(f'Digest {digest_id} sent.')\n")

        assert check_style._log_messages(tree, "x.py") == [
            "x.py:1: log message is not a constant"
        ]

    def test_a_formatted_message_is_reported(self) -> None:
        tree = _tree("logger.warning('Digest %s sent.' % digest_id)\n")

        assert len(check_style._log_messages(tree, "x.py")) == 1

    def test_a_call_on_something_else_is_ignored(self) -> None:
        tree = _tree("parser.error(f'bad {value}')\n")

        assert check_style._log_messages(tree, "x.py") == []


class TestInterfaces:
    def test_an_interface_that_is_not_abstract_is_reported(self) -> None:
        tree = _tree("class ImplementsClock:\n    pass\n")

        assert check_style._interfaces(tree, "x.py") == [
            "x.py:1: ImplementsClock is not an ABC"
        ]

    def test_an_abstract_interface_is_accepted(self) -> None:
        tree = _tree("class ImplementsClock(ABC):\n    pass\n")

        assert check_style._interfaces(tree, "x.py") == []


class TestImports:
    def test_the_pipeline_may_not_import_the_api(self) -> None:
        tree = _tree("from app.api import routes\n")

        assert check_style._imports(tree, "pipeline/run.py") == [
            "pipeline/run.py:1: pipeline imports app.api"
        ]

    def test_a_repository_may_not_import_the_pipeline(self) -> None:
        tree = _tree("from app.pipeline.run import RunOutcome\n")

        assert len(check_style._imports(tree, "repositories/runs.py")) >= 1

    def test_the_api_may_import_the_pipeline(self) -> None:
        tree = _tree("from app.pipeline import run\n")

        assert check_style._imports(tree, "api/routes.py") == []


class TestShape:
    def test_a_match_without_a_default_is_reported(self) -> None:
        tree = _tree("match a:\n    case 1:\n        pass\n")

        assert check_style._shape(tree, "a.py") == ["a.py:1: match without a `case _:`"]

    def test_a_module_docstring_is_reported(self) -> None:
        tree = _tree('"""Text."""\n')

        assert check_style._shape(tree, "a.py") == ["a.py:1: module docstring"]


class TestBlankLines:
    @pytest.mark.parametrize(
        ("body", "missing", "surplus"),
        [
            ("a = 1\n    b = 2", [], []),
            ("a = 1\n\n    b = 2", [], [3]),
            ("a = 1\n    return a", [2], []),
            ("a = 1\n\n    return a", [], []),
            ("if a:\n        pass\n    b = 2", [3], []),
            ("b = f(\n        1,\n    )\n    c = 2", [4], []),
            ('"""Text."""\n    a = 1', [2], []),
            ("a = 1\n    # Why.\n    return a", [2], []),
        ],
    )
    def test_the_blank_lines_of_a_function(
        self, body: str, missing: list[int], surplus: list[int]
    ) -> None:
        text = f"def f() -> None:\n    {body}\n"

        assert check_style._blank_lines(text, is_test=False) == (missing, surplus)

    def test_the_phases_of_a_test_may_stand_apart(self) -> None:
        text = "def f() -> None:\n    a = 1\n\n    b = 2\n"

        assert check_style._blank_lines(text, is_test=True) == ([], [])


@pytest.mark.requirement("QR3")
def test_the_code_follows_the_rules() -> None:
    assert check_style.main() == 0
