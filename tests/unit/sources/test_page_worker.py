"""What the process that reads linked pages does around the reading, run here in this
process. That it is one of its own is in `tests/integration/test_isolated_pages.py`."""

import pytest

from app.sources import page_worker
from app.sources import pages
from tests.instrumentation import logs


@pytest.mark.requirement("FR1.5")
def test_an_exception_is_logged_and_no_page_goes_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def raising(_http: object, _urls: object) -> None:
        raise RuntimeError("page on fire")

    monkeypatch.setattr(pages, "read_linked", raising)

    answer = page_worker._answer_or_nothing(
        page_worker.PagesRequest(urls=("https://a.example.org/x",), log_scope={})
    )

    assert answer == page_worker.PagesAnswer()
    assert logs.interface_record(caplog, "The process that reads pages raised.") == {}
