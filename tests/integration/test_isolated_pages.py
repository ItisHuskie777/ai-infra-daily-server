"""The pages an article links to are read by a process of its own. These tests start
real ones (`tests/fakes/page_worker.py`)."""

from pathlib import Path

import pytest

from app import settings
from app.sources.isolated_pages import IsolatedPageReader
from tests.fakes import page_worker
from tests.instrumentation import logs

pytestmark = pytest.mark.requirement("QA2")

_FAILED = "Reading linked pages failed."


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "secret-of-the-parent")

    monkeypatch.setattr(
        settings,
        "SOURCE_PROCESS_ENVIRONMENT",
        {
            **settings.SOURCE_PROCESS_ENVIRONMENT,
            "PYTHONPATH": str(Path.cwd()),
            "TEST_CPU_SECONDS": "5",
        },
    )


def _reader() -> IsolatedPageReader:
    return IsolatedPageReader(command=page_worker.COMMAND)


async def test_the_process_has_no_secret_and_answers_only_what_was_asked() -> None:
    url = "https://page.example.org/reads-own-environment"

    read = await _reader().read([url])

    assert list(read) == [url]
    assert "PATH=" in read[url].text
    assert "secret-of-the-parent" not in read[url].text


async def test_it_cannot_read_the_environment_of_the_content_run() -> None:
    url = "https://page.example.org/reads-environment-of-parent"

    assert (await _reader().read([url]))[url].text == "refused"


@pytest.mark.parametrize(
    ("misdeed", "error"),
    [
        ("blocks-the-loop", "out_of_processor_time"),
        ("takes-memory", "out_of_memory"),
        ("floods", "too_much_output"),
        ("crashes", "crashed"),
    ],
)
async def test_a_page_that_breaks_the_process_is_a_page_not_read(
    caplog: pytest.LogCaptureFixture, misdeed: str, error: str
) -> None:
    assert await _reader().read([f"https://page.example.org/{misdeed}"]) == {}
    assert logs.interface_record(caplog, _FAILED) == {"error": error}


async def test_a_process_that_hangs_is_given_up(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "ORIGINAL_PAGES_SECONDS", 0.5)

    read = await _reader().read(["https://page.example.org/blocks-without-work"])

    assert read == {}
    assert logs.interface_record(caplog, _FAILED) == {"error": "deadline_exceeded"}
