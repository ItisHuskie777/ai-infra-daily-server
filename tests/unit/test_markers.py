"""A PostgreSQL test cannot be left out without anybody seeing it."""

import pytest

pytest_plugins = ["pytester"]

_HOOKS = """
from tests.conftest import pytest_collection_modifyitems
from tests.conftest import pytest_runtest_makereport

def pytest_configure(config):
    config.addinivalue_line("markers", "postgres: needs a server")
"""
_SKIPPED = """
import pytest

@pytest.mark.postgres
def test_of_the_server():
    pytest.skip("no server")

def test_of_anything_else():
    pytest.skip("not here")
"""
_UNMARKED = """
import pytest

@pytest.fixture
def postgres_server():
    return "address"

def test_of_the_server(postgres_server):
    pass
"""


class TestPostgresMarker:
    def test_a_skipped_test_fails_on_ci(
        self, pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CI", "true")
        pytester.makeconftest(_HOOKS)
        pytester.makepyfile(_SKIPPED)

        result = pytester.runpytest_inprocess("-p", "no:cacheprovider")

        assert result.parseoutcomes() == {"failed": 1, "skipped": 1}

    def test_a_skipped_test_is_only_skipped_elsewhere(
        self, pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CI", raising=False)
        pytester.makeconftest(_HOOKS)
        pytester.makepyfile(_SKIPPED)

        result = pytester.runpytest_inprocess("-p", "no:cacheprovider")

        assert result.parseoutcomes() == {"skipped": 2}

    def test_a_test_that_uses_the_server_without_the_marker_stops_the_run(
        self, pytester: pytest.Pytester
    ) -> None:
        pytester.makeconftest(_HOOKS)
        pytester.makepyfile(_UNMARKED)

        result = pytester.runpytest_inprocess("-p", "no:cacheprovider")

        assert result.ret is pytest.ExitCode.USAGE_ERROR
        result.stderr.fnmatch_lines(["*not marked `postgres`*test_of_the_server*"])
