"""The log records of the adapters that are part of the interface
(`tests/contracts/log_records.py`): one test per record, and one per place where the
same message is logged from two functions.

An adapter turns a failure of an outside system into an error value, and the value
says less than the failure did: `network` for a reset connection, `migration_failed`
for either of two causes. The record is where the operator reads which URL, which
migration or which attempt it was, so each test pins the level, the message and the
values of the fields, and the error value the record goes with.
"""

from pathlib import Path
from typing import Self

import httpx
import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from app import settings
from app.adapters import llm
from app.adapters.browser import BrowserError
from app.adapters.browser import PlaywrightBrowser
from app.adapters.database import DatabaseError
from app.adapters.database import SqliteDatabase
from app.adapters.email import EmailError
from app.adapters.http import HttpError
from app.adapters.llm import LlmError
from app.adapters.llm import UnconfiguredLlm
from app.result import is_error
from tests.fakes.http import TableHttp
from tests.fakes.http import response
from tests.instrumentation import logs
from tests.unit.adapters.http_doubles import PUBLIC
from tests.unit.adapters.http_doubles import client_over
from tests.unit.adapters.http_doubles import resolve_to
from tests.unit.adapters.test_database import write
from tests.unit.adapters.test_email import ENDPOINT
from tests.unit.adapters.test_email import adapter
from tests.unit.adapters.test_email import send
from tests.unit.adapters.test_llm import Server
from tests.unit.adapters.test_llm import ask
from tests.unit.adapters.test_llm import completion

_PAGE = "https://notes.example.org/explore/42"


class _FailingBrowser:
    """Stands in for the Chromium that `PlaywrightBrowser` launches. Every page it
    opens fails to load with the given error; the rest of what `render` calls does
    nothing."""

    def __init__(self, failure: Exception) -> None:
        self._failure = failure
        self.closed_contexts = 0

    async def new_context(self, **_: object) -> Self:
        return self

    async def add_cookies(self, cookies: object) -> None:
        return None

    async def new_page(self) -> Self:
        return self

    async def goto(self, url: str, **_: object) -> None:
        raise self._failure

    async def close(self) -> None:
        self.closed_contexts += 1


def _browser_over(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> PlaywrightBrowser:
    fake = _FailingBrowser(failure)

    async def launched(self: PlaywrightBrowser) -> _FailingBrowser:
        return fake

    monkeypatch.setattr(PlaywrightBrowser, "_launched", launched)

    return PlaywrightBrowser()


class TestBrowser:
    async def test_a_page_that_does_not_load_in_time_is_a_warning_with_its_url(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        browser = _browser_over(monkeypatch, PlaywrightTimeoutError("30000ms exceeded"))

        rendered = await browser.render(_PAGE, cookie_header="session=abc")

        assert rendered is BrowserError.TIMEOUT

        assert logs.interface_record(caplog, "Browser navigation timed out.") == {
            "url": _PAGE
        }

    @pytest.mark.parametrize(
        ("script", "expected"),
        [(None, BrowserError.NAVIGATION), ("document.title", BrowserError.SCRIPT)],
    )
    async def test_a_page_the_browser_raises_on_is_an_error_with_its_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        script: str | None,
        expected: BrowserError,
    ) -> None:
        browser = _browser_over(monkeypatch, PlaywrightError("net::ERR_ABORTED"))

        rendered = await browser.render(_PAGE, cookie_header="", script=script)

        assert rendered is expected

        assert logs.interface_record(caplog, "Browser rendering failed.") == {
            "url": _PAGE
        }


class TestDatabase:
    async def test_a_file_that_ends_inside_a_statement_is_an_error_with_its_name(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        database = SqliteDatabase(str(tmp_path / "test.sqlite"))
        directory = tmp_path / "migrations"
        write(directory, "0001_ok.sql", "CREATE TABLE kept (v TEXT);")
        write(directory, "0002_cut.sql", "CREATE TABLE half (v TEXT")

        outcome = await database.migrate(directory)

        assert outcome is DatabaseError.MIGRATION_FAILED

        assert logs.interface_record(
            caplog, "Database migration has an unterminated statement."
        ) == {"migration": "0002_cut.sql"}

    async def test_a_statement_sqlite_rejects_is_an_error_with_the_file_name(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        database = SqliteDatabase(str(tmp_path / "test.sqlite"))
        directory = tmp_path / "migrations"
        write(directory, "0001_ok.sql", "CREATE TABLE kept (v TEXT);")
        write(directory, "0002_bad.sql", "INSERT INTO missing VALUES (1);")

        outcome = await database.migrate(directory)

        assert outcome is DatabaseError.MIGRATION_FAILED

        assert logs.interface_record(caplog, "Database migration failed.") == {
            "migration": "0002_bad.sql"
        }


class TestEmail:
    async def test_a_refusal_is_an_error_with_the_status_and_500_characters_of_body(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        http = TableHttp()
        http.serve(ENDPOINT, response(ENDPOINT, "a" * 500 + "b" * 100, status=422))

        sent = await send(adapter(http))

        assert sent is EmailError.REJECTED

        assert logs.interface_record(
            caplog, "Email provider rejected the message."
        ) == {"status": 422, "body": "a" * 500}


class TestHttpGet:
    async def test_a_redirect_to_a_private_address_is_a_warning_with_that_address(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The URL in the record is the hop that was refused, which the caller never
        named and so cannot know otherwise."""

        client = client_over(
            lambda _request: httpx.Response(
                302, headers={"location": "http://169.254.169.254/latest"}
            )
        )

        answer = await client.get(f"http://{PUBLIC}/start")

        assert answer is HttpError.FORBIDDEN_ADDRESS

        assert logs.interface_record(
            caplog, "Refused a request to a URL with no public address."
        ) == {"url": "http://169.254.169.254/latest"}

    async def test_a_host_that_does_not_resolve_is_not_called_a_private_address(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A feed whose domain has lapsed is the common case of this record. The
        message has to be true for it."""

        resolve_to(monkeypatch, {})

        answer = await client_over(lambda _request: httpx.Response(200)).get(
            "http://gone.example/feed"
        )

        assert is_error(answer)
        assert "private" not in caplog.text

        assert logs.interface_record(
            caplog, "Refused a request to a URL with no public address."
        ) == {"url": "http://gone.example/feed"}

    async def test_redirects_that_do_not_end_are_a_warning_with_the_url_asked_for(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            hop = int(request.url.path.removeprefix("/")) + 1

            return httpx.Response(302, headers={"location": f"http://{PUBLIC}/{hop}"})

        answer = await client_over(handler).get(f"http://{PUBLIC}/0")

        assert answer is HttpError.TOO_MANY_REDIRECTS

        assert logs.interface_record(caplog, "HTTP redirects did not end.") == {
            "url": f"http://{PUBLIC}/0"
        }

    async def test_a_host_whose_every_address_refuses_is_a_warning_with_the_url(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        resolve_to(monkeypatch, {"down.example": [PUBLIC, "93.184.216.35"]})

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        answer = await client_over(handler).get("http://down.example/feed")

        assert answer is HttpError.NETWORK

        assert logs.interface_record(caplog, "HTTP request failed.") == {
            "url": "http://down.example/feed"
        }

    async def test_a_get_that_times_out_is_a_warning_with_the_url(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The host is a name, so the test also shows that the record carries the URL
        asked for and not the address the request was pinned to."""

        resolve_to(monkeypatch, {"slow.example": [PUBLIC]})

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("slow")

        answer = await client_over(handler).get("http://slow.example/feed")

        assert answer is HttpError.TIMEOUT

        assert logs.interface_record(caplog, "HTTP request timed out.") == {
            "url": "http://slow.example/feed"
        }

    async def test_a_get_that_fails_below_http_is_a_warning_with_the_url(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        resolve_to(monkeypatch, {"reset.example": [PUBLIC]})

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadError("reset")

        answer = await client_over(handler).get("http://reset.example/feed")

        assert answer is HttpError.NETWORK

        assert logs.interface_record(caplog, "HTTP request failed.") == {
            "url": "http://reset.example/feed"
        }

    async def test_a_body_over_the_limit_is_a_warning_with_the_url(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(settings, "MAX_RESPONSE_BYTES", 100)
        resolve_to(monkeypatch, {"large.example": [PUBLIC]})
        client = client_over(lambda _request: httpx.Response(200, content=b"x" * 101))

        answer = await client.get("http://large.example/feed")

        assert answer is HttpError.TOO_LARGE

        assert logs.interface_record(caplog, "HTTP response too large.") == {
            "url": "http://large.example/feed"
        }


class TestHttpPost:
    async def test_a_post_that_times_out_is_a_warning_with_the_url(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("slow")

        answer = await client_over(handler).post_json("https://api.example/emails", {})

        assert answer is HttpError.TIMEOUT

        assert logs.interface_record(caplog, "HTTP request timed out.") == {
            "url": "https://api.example/emails"
        }

    async def test_a_post_that_fails_below_http_is_a_warning_with_the_url(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        answer = await client_over(handler).post_json("https://api.example/emails", {})

        assert answer is HttpError.NETWORK

        assert logs.interface_record(caplog, "HTTP request failed.") == {
            "url": "https://api.example/emails"
        }


class TestLlm:
    async def test_each_reply_that_fails_the_schema_is_a_warning_with_its_attempt(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Two different wrong replies, so the problems in each record are seen to
        be those of its own attempt."""

        server = Server(
            completion('{"name": "", "count": 5}'), completion('{"name": "a"}')
        )

        answer = await ask(server)

        assert answer is LlmError.INVALID_RESPONSE

        assert logs.interface_records(
            caplog, "LLM reply did not match the schema."
        ) == [
            {
                "attempt": 1,
                "schema": "Answer",
                "problems": "- name: String should have at least 1 character",
            },
            {"attempt": 2, "schema": "Answer", "problems": "- count: Field required"},
        ]

    async def test_a_rate_limit_is_a_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = Server(httpx.Response(429, json={"error": {"message": "slow down"}}))

        assert await ask(server) is LlmError.RATE_LIMITED
        assert logs.interface_record(caplog, "LLM rate limited.") == {}

    async def test_a_refused_key_is_an_error(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = Server(httpx.Response(401, json={"error": {"message": "bad key"}}))

        assert await ask(server) is LlmError.UNAUTHORISED
        assert logs.interface_record(caplog, "LLM rejected the API key.") == {}

    async def test_any_other_provider_failure_is_an_error_with_a_traceback(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = Server(httpx.Response(500, json={"error": {"message": "boom"}}))

        assert await ask(server) is LlmError.NETWORK
        assert logs.interface_record(caplog, "LLM request failed.") == {}

    async def test_a_reply_cut_off_at_the_token_limit_is_a_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The reply is valid, so the cut-off record is the only one: a reply can
        reach the limit exactly at its closing brace."""

        server = Server(completion('{"name": "a", "count": 2}', finish_reason="length"))

        await ask(server)

        assert (
            logs.interface_record(caplog, "LLM reply was cut off at the token limit.")
            == {}
        )

        assert len(caplog.records) == 1

    def test_building_the_model_without_a_key_is_a_warning(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "")

        assert isinstance(llm.default(), UnconfiguredLlm)

        assert (
            logs.interface_record(
                caplog, "No LLM API key configured; model calls will fail."
            )
            == {}
        )
