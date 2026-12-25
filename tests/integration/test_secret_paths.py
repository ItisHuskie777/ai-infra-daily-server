"""QA6a on the paths where a secret is most likely to get out: the failures.

A request that succeeds shows nothing. A request that fails produces an error, and
an error is text that somebody else wrote: a provider that repeats the request it
refused, a client library that quotes the header it could not send, an exception
whose message the service stores with the run. Each test below makes one such
failure with a canary in the foreign text and searches what the service then logs
and stores.

The real adapters are used over scripted transports, because the fakes never
hold a key.
"""

import argparse
import logging

import httpx
import openai
import pytest

from app import cli
from app import settings
from app.adapters.email import BatchFailure
from app.adapters.email import EmailMessage
from app.adapters.email import ResendEmail
from app.adapters.llm import LlmError
from app.adapters.llm import OpenAiCompatibleLlm
from app.models import Language
from app.models import RssConfig
from app.models import Source
from app.models import SourceCategory
from app.sources import fetch_all
from tests.fakes.http import TableHttp
from tests.fakes.http import response
from tests.fakes.world import World
from tests.instrumentation import logs
from tests.instrumentation.secrets import Watch
from tests.unit.adapters.test_llm import Answer
from tests.unit.adapters.test_llm import completion

pytestmark = pytest.mark.requirement("QA6a")

_RESEND = "https://api.resend.com/emails/batch"
_MESSAGE = EmailMessage(
    sender="Digest <d@example.org>",
    to="reader@example.org",
    subject="s",
    html="<p>h</p>",
    text="h",
)


def watched(caplog: pytest.LogCaptureFixture) -> Watch:
    """A watch that has seen every record the test logged, at every level."""

    watch = Watch()

    for record in caplog.records:
        watch.log_record(record)

    return watch


def model_over(handler: httpx.MockTransport) -> OpenAiCompatibleLlm:
    client = openai.AsyncOpenAI(
        api_key=settings.LLM_API_KEY,
        base_url="https://llm.invalid/v1",
        http_client=httpx.AsyncClient(transport=handler),
        max_retries=0,
    )

    return OpenAiCompatibleLlm(client, model="test-model")


class TestTheEmailProvider:
    async def test_a_refusal_that_repeats_the_request_does_not_put_the_key_in_the_log(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A provider, or a proxy in front of it, can answer with the headers it was
        sent."""

        caplog.set_level(logging.DEBUG)
        http = TableHttp()
        key = settings.RESEND_API_KEY

        http.serve(
            _RESEND,
            response(
                _RESEND,
                f'{{"message":"invalid request","received":{{"authorization":'
                f'"Bearer {key}"}}}}',
                status=403,
            ),
        )

        mail = ResendEmail(http, api_key=key)

        sent = await mail.send_batch([_MESSAGE], idempotency_key="k1")

        assert isinstance(sent, BatchFailure)
        assert sent.status == 403

        assert [record.getMessage() for record in caplog.records] == [
            "Email provider refused a batch."
        ]

        assert watched(caplog).findings == []

    async def test_the_request_itself_carries_the_key_in_the_header_and_nowhere_else(
        self,
    ) -> None:
        http = TableHttp()
        http.serve(_RESEND, response(_RESEND, '{"data":[{"id":"m1"}]}'))
        key = settings.RESEND_API_KEY
        mail = ResendEmail(http, api_key=key)

        await mail.send_batch([_MESSAGE], idempotency_key="k1")

        ((url, payload, headers),) = http.posts
        watch = Watch()
        watch.text("request", "url and body", f"{url}\n{payload}")
        assert watch.findings == []
        assert headers["authorization"] == f"Bearer {key}"


class TestTheModelProvider:
    @pytest.mark.parametrize("status", [400, 403, 500])
    async def test_an_error_reply_that_quotes_the_key_does_not_put_it_in_the_log(
        self, caplog: pytest.LogCaptureFixture, status: int
    ) -> None:
        """The client library puts the body of an error reply into its exception,
        and the adapter logs that exception with its traceback."""

        caplog.set_level(logging.DEBUG)
        key = settings.LLM_API_KEY

        def refuse(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == f"Bearer {key}"

            return httpx.Response(
                status, json={"error": {"message": f"bad request with key {key}"}}
            )

        answer = await model_over(httpx.MockTransport(refuse)).complete_json(
            system="s", user="u", schema=Answer
        )

        assert answer is LlmError.NETWORK
        assert "LLM request failed." in [r.getMessage() for r in caplog.records]
        assert watched(caplog).findings == []

    async def test_a_header_the_client_could_not_send_does_not_put_the_key_in_the_log(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """What happens with a key that has a carriage return at its end, from an
        environment file written on another system: the HTTP library refuses the
        header and quotes it in the refusal."""

        caplog.set_level(logging.DEBUG)
        key = settings.LLM_API_KEY

        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.LocalProtocolError(
                f"Illegal header value b'Bearer {key}\\r'", request=request
            )

        answer = await model_over(httpx.MockTransport(refuse)).complete_json(
            system="s", user="u", schema=Answer
        )

        assert answer is LlmError.NETWORK
        assert watched(caplog).findings == []

    async def test_a_refused_key_is_logged_without_the_key(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        key = settings.LLM_API_KEY

        refuse = httpx.MockTransport(
            lambda _request: httpx.Response(
                401, json={"error": {"message": f"Incorrect API key provided: {key}"}}
            )
        )

        answer = await model_over(refuse).complete_json(
            system="s", user="u", schema=Answer
        )

        assert answer is LlmError.UNAUTHORISED
        assert watched(caplog).findings == []

    async def test_a_reply_that_does_not_validate_is_logged_without_the_key(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The problems of a rejected reply go into the log and into the second
        request. They name fields and say what is wrong, without the input."""

        caplog.set_level(logging.DEBUG)
        key = settings.LLM_API_KEY

        echo = httpx.MockTransport(
            lambda _request: completion(f'{{"name": "", "count": "{key}"}}')
        )

        answer = await model_over(echo).complete_json(
            system="s", user="u", schema=Answer
        )

        assert answer is LlmError.INVALID_RESPONSE
        assert watched(caplog).findings == []


class TestAnExceptionWithASecretInItsText:
    """The service does not write these texts; a library does. The cookie of a
    platform is in the message of the browser that could not set it, a key in the
    message of the client that could not send it."""

    async def test_an_adapter_that_raises_leaves_no_secret_in_the_log_or_the_database(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        cookie = settings.X_COOKIE.split("; ")[0]

        beta = Source(
            id="beta",
            name="beta",
            category=SourceCategory.MEDIA,
            language=Language.EN,
            enabled=True,
            weight=1.0,
            config=RssConfig(url="https://beta.example.org/feed"),
        )

        world.adapter.explode("beta", RuntimeError(f"Invalid cookie fields: {cookie}"))

        await fetch_all.fetch_all(world.ctx, [beta], adapters=world.adapters)

        watch = watched(caplog)
        await watch.database(world.database)

        rows = await world.database.fetch_all(
            "SELECT detail FROM source_runs WHERE source_id = 'beta'"
        )

        assert "Source adapter raised." in [r.getMessage() for r in caplog.records]
        assert watch.findings == []
        assert rows == [{"detail": "Invalid cookie fields: auth_token=[X_COOKIE]"}]

    def test_a_command_that_crashes_is_logged_and_leaves_no_traceback_of_its_own(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An exception that leaves `main` is printed by the interpreter, with its
        message as it is, to wherever the standard error of the container goes."""

        caplog.set_level(logging.DEBUG)
        key = settings.RESEND_API_KEY

        async def crash(_args: argparse.Namespace) -> int:
            raise RuntimeError(f"Illegal header value b'Bearer {key}'")

        monkeypatch.setattr("sys.argv", ["aid", "deliver"])
        monkeypatch.setattr(cli.logging, "configure", lambda **_: None)
        monkeypatch.setitem(cli._COMMANDS, "deliver", crash)

        with pytest.raises(SystemExit) as stopped:
            cli.main()

        assert stopped.value.code == 1
        assert logs.interface_record(caplog, "Command crashed.") == {}
        assert watched(caplog).findings == []
