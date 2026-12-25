"""Fault injection at the HTTP transport under the real OpenAI client (QA5), and
schema-based generation of model replies.

`complete_json` is the one place where text from the model becomes data. The mock
transport lets a test script the exact sequence of replies, so the retry count is
observed and not assumed; replies generated from each reply schema, and corrupted
variants of them, check that nothing unvalidated ever gets through.
"""

import json
from collections.abc import Callable

import httpx
import openai
import pydantic
import pytest
from hypothesis import example
from hypothesis import given
from hypothesis import strategies as st
from hypothesis_jsonschema import from_schema

from app import settings
from app.adapters import llm
from app.adapters.llm import LlmError
from app.adapters.llm import OpenAiCompatibleLlm
from app.adapters.llm import UnconfiguredLlm
from app.pipeline import edit
from app.pipeline import originals
from app.pipeline import rank
from app.pipeline import summarise
from app.result import is_error

type Handler = Callable[[httpx.Request], httpx.Response]

REPLY_SCHEMAS: tuple[type[pydantic.BaseModel], ...] = (
    rank._ScoreSheet,
    edit._Plan,
    summarise._ModelSummary,
    originals._Verdict,
)


class Answer(pydantic.BaseModel):
    name: str = pydantic.Field(min_length=1)
    count: int


def completion(
    content: str | None, *, finish_reason: str = "stop", usage: bool = True
) -> httpx.Response:
    body: dict[str, object] = {
        "id": "cmpl-1",
        "object": "chat.completion",
        "created": 0,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": {"role": "assistant", "content": content},
            }
        ],
    }

    if usage:
        body["usage"] = {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}

    return httpx.Response(200, json=body)


class Server:
    """Answers each request with the next scripted reply and keeps the requests."""

    def __init__(self, *replies: httpx.Response | Exception) -> None:
        self._replies = list(replies)
        self.bodies: list[dict[str, object]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content))
        reply = self._replies.pop(0) if len(self._replies) > 1 else self._replies[0]

        if isinstance(reply, Exception):
            raise reply

        return reply

    def user_message(self, index: int) -> str:
        messages = self.bodies[index]["messages"]
        assert isinstance(messages, list)

        return str(messages[1]["content"])

    def system_message(self, index: int) -> str:
        messages = self.bodies[index]["messages"]
        assert isinstance(messages, list)

        return str(messages[0]["content"])


def model_over(handler: Handler) -> OpenAiCompatibleLlm:
    client = openai.AsyncOpenAI(
        api_key="test-key",
        base_url="https://llm.invalid/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        max_retries=0,
    )

    return OpenAiCompatibleLlm(client, model="test-model")


async def ask(server: Server, schema: type[pydantic.BaseModel] = Answer) -> object:
    return await model_over(server).complete_json(
        system="SYSTEM", user="USER", schema=schema, temperature=0.0
    )


@pytest.mark.requirement("QA5")
class TestCompleteJson:
    async def test_a_valid_first_reply_is_returned_after_one_request(self) -> None:
        server = Server(completion('{"name": "a", "count": 2}'))

        answer = await ask(server)

        assert answer == Answer(name="a", count=2)
        assert len(server.bodies) == 1

    async def test_the_request_carries_the_schema_the_prompts_and_the_settings(
        self,
    ) -> None:
        server = Server(completion('{"name": "a", "count": 2}'))

        await model_over(server).complete_json(
            system="SYSTEM", user="USER", schema=Answer, temperature=0.7
        )

        body = server.bodies[0]
        assert body["model"] == "test-model"
        assert body["temperature"] == 0.7
        assert body["response_format"] == {"type": "json_object"}
        assert server.user_message(0) == "USER"
        system = server.system_message(0)
        assert system.startswith("SYSTEM\n\n")
        assert json.dumps(Answer.model_json_schema(), ensure_ascii=False) in system

    async def test_the_default_temperature_is_low(self) -> None:
        server = Server(completion('{"name": "a", "count": 2}'))

        await model_over(server).complete_json(
            system="SYSTEM", user="USER", schema=Answer
        )

        assert server.bodies[0]["temperature"] == 0.2

    async def test_an_invalid_reply_is_asked_for_again_with_the_problems(
        self,
    ) -> None:
        server = Server(
            completion('{"name": "", "count": "many"}'),
            completion('{"name": "b", "count": 3}'),
        )

        answer = await ask(server)

        assert answer == Answer(name="b", count=3)
        assert len(server.bodies) == 2
        retry = server.user_message(1)
        assert retry.startswith("USER\n\nYour previous reply was rejected")
        assert "- name: " in retry
        assert "- count: " in retry
        assert server.system_message(1) == server.system_message(0)

    async def test_two_invalid_replies_end_as_an_error_after_two_requests(
        self,
    ) -> None:
        server = Server(completion('{"name": ""}'))

        answer = await ask(server)

        assert answer is LlmError.INVALID_RESPONSE
        assert len(server.bodies) == llm._JSON_ATTEMPTS == 2

    @pytest.mark.parametrize(
        "content",
        ["not json", "[1, 2]", "null", '"text"', '{"name": "a"', "{}", "42"],
    )
    async def test_a_reply_that_is_not_the_object_asked_for_is_an_error(
        self, content: str
    ) -> None:
        server = Server(completion(content))

        assert await ask(server) is LlmError.INVALID_RESPONSE
        assert len(server.bodies) == 2

    @pytest.mark.parametrize("content", [None, ""])
    async def test_an_empty_reply_is_an_error_without_a_second_request(
        self, content: str | None
    ) -> None:
        server = Server(completion(content))

        assert await ask(server) is LlmError.INVALID_RESPONSE
        assert len(server.bodies) == 1

    async def test_a_reply_without_choices_is_an_error(self) -> None:
        server = Server(
            httpx.Response(
                200,
                json={
                    "id": "cmpl-1",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "test-model",
                    "choices": [],
                },
            )
        )

        assert await ask(server) is LlmError.INVALID_RESPONSE
        assert len(server.bodies) == 1

    async def test_a_reply_cut_off_at_the_token_limit_is_still_validated(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = Server(completion('{"name": "a", "cou', finish_reason="length"))

        with caplog.at_level("WARNING"):
            answer = await ask(server)

        assert answer is LlmError.INVALID_RESPONSE
        assert "LLM reply was cut off at the token limit." in caplog.messages

    async def test_a_complete_reply_is_not_reported_as_cut_off(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = Server(completion('{"name": "a", "count": 1}', usage=False))

        with caplog.at_level("WARNING"):
            answer = await ask(server)

        assert answer == Answer(name="a", count=1)
        assert caplog.messages == []

    @pytest.mark.parametrize(
        ("reply", "expected"),
        [
            (
                httpx.Response(429, json={"error": {"message": "slow down"}}),
                LlmError.RATE_LIMITED,
            ),
            (
                httpx.Response(401, json={"error": {"message": "bad key"}}),
                LlmError.UNAUTHORISED,
            ),
            (
                httpx.Response(500, json={"error": {"message": "boom"}}),
                LlmError.NETWORK,
            ),
            (
                httpx.Response(400, json={"error": {"message": "bad request"}}),
                LlmError.NETWORK,
            ),
            (httpx.ConnectError("refused"), LlmError.NETWORK),
            (httpx.ReadTimeout("slow"), LlmError.NETWORK),
        ],
    )
    async def test_a_provider_failure_becomes_an_error_value_at_once(
        self, reply: httpx.Response | Exception, expected: LlmError
    ) -> None:
        server = Server(reply)

        assert await ask(server) is expected
        assert len(server.bodies) == 1

    async def test_a_failure_on_the_retry_is_returned(self) -> None:
        server = Server(
            completion("{}"),
            httpx.Response(429, json={"error": {"message": "slow down"}}),
        )

        assert await ask(server) is LlmError.RATE_LIMITED
        assert len(server.bodies) == 2

    async def test_extra_keys_are_handled_as_the_schema_says(self) -> None:
        class Strict(pydantic.BaseModel):
            model_config = pydantic.ConfigDict(extra="forbid")

            name: str

        lenient = await ask(Server(completion('{"name": "a", "count": 1, "x": 1}')))
        strict = await ask(Server(completion('{"name": "a", "x": 1}')), Strict)

        assert lenient == Answer(name="a", count=1)
        assert strict is LlmError.INVALID_RESPONSE


class TestProblems:
    def problems_of(self, payload: dict[str, object]) -> str:
        class Wide(pydantic.BaseModel):
            a: int
            b: int
            c: int
            d: int
            e: int
            f: int
            g: int

        with pytest.raises(pydantic.ValidationError) as caught:
            Wide.model_validate(payload)

        return llm._problems(caught.value)

    def test_each_problem_is_one_line_with_its_location(self) -> None:
        lines = self.problems_of({"a": "x", "b": 1, "c": 1, "d": 1, "e": 1, "f": 1})

        assert lines.split("\n") == [
            "- a: Input should be a valid integer, unable to parse string as an "
            "integer",
            "- g: Field required",
        ]

    def test_at_most_five_problems_are_listed(self) -> None:
        lines = self.problems_of({})

        assert lines.count("\n") == 4

        assert [line[:3] for line in lines.split("\n")] == [
            "- a",
            "- b",
            "- c",
            "- d",
            "- e",
        ]

    def test_a_nested_location_is_joined_with_dots(self) -> None:
        with pytest.raises(pydantic.ValidationError) as caught:
            rank._ScoreSheet.model_validate({"scores": [{"event_id": "e"}]})

        assert "- scores.0.relevance: Field required" in llm._problems(caught.value)

    def test_a_problem_with_the_whole_reply_is_named_reply(self) -> None:
        with pytest.raises(pydantic.ValidationError) as caught:
            Answer.model_validate_json("[]")

        assert llm._problems(caught.value).startswith("- reply: ")


def _corrupted(valid: object) -> st.SearchStrategy[object]:
    """A valid reply, or the same reply with one part removed or replaced."""

    if not isinstance(valid, dict) or len(valid) == 0:
        return st.one_of(st.just(valid), st.just([valid]), st.just(None))

    keys = sorted(valid)

    junk = st.one_of(
        st.none(), st.integers(), st.text(max_size=5), st.lists(st.integers())
    )

    return st.one_of(
        st.just(valid),
        st.sampled_from(keys).map(
            lambda key: {name: value for name, value in valid.items() if name != key}
        ),
        st.tuples(st.sampled_from(keys), junk).map(
            lambda pair: {**valid, pair[0]: pair[1]}
        ),
    )


@pytest.mark.requirement("QA5")
class TestReplySchemas:
    @pytest.mark.parametrize("schema", REPLY_SCHEMAS, ids=lambda s: s.__name__)
    @given(data=st.data())
    @example(data=None)
    async def test_only_a_validated_model_or_an_error_comes_back(
        self, schema: type[pydantic.BaseModel], data: st.DataObject | None
    ) -> None:
        if data is None:
            reply: object = {}
        else:
            valid = data.draw(from_schema(schema.model_json_schema()))
            reply = data.draw(_corrupted(valid))

        server = Server(completion(json.dumps(reply)))

        answer = await ask(server, schema)

        if is_error(answer):
            assert answer is LlmError.INVALID_RESPONSE
            assert len(server.bodies) == 2

            with pytest.raises(pydantic.ValidationError):
                schema.model_validate(reply)
        else:
            assert type(answer) is schema
            assert answer == schema.model_validate(reply)
            assert len(server.bodies) == 1

    @pytest.mark.parametrize("schema", REPLY_SCHEMAS, ids=lambda s: s.__name__)
    @given(content=st.text(max_size=200))
    @example(content="\x00")
    @example(content='{"scores": NaN}')
    async def test_arbitrary_text_never_raises(
        self, schema: type[pydantic.BaseModel], content: str
    ) -> None:
        server = Server(completion(content))

        answer = await ask(server, schema)

        assert is_error(answer) or type(answer) is schema


class TestUnconfigured:
    async def test_the_stand_in_refuses_every_call(self) -> None:
        answer = await UnconfiguredLlm().complete_json(
            system="s", user="u", schema=Answer
        )

        assert answer is LlmError.NOT_CONFIGURED

    def test_no_key_gives_the_stand_in(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "")

        assert isinstance(llm.default(), UnconfiguredLlm)

    def test_a_key_gives_the_real_adapter_on_the_configured_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "sk-test")

        built = llm.default()

        assert isinstance(built, OpenAiCompatibleLlm)
        assert built._model == settings.LLM_MODEL
        assert str(built._client.base_url).startswith(settings.DEEPSEEK_BASE_URL)
        assert built._client.api_key == "sk-test"
        assert built._client.max_retries == 2

    def test_every_error_names_its_service(self) -> None:
        assert {error.service() for error in LlmError} == {"llm"}


@pytest.mark.requirement("QA4a")
class TestWhatOneCallCanCost:
    """The bound on the calls of a run (`tests/instrumentation/cost.py`) counts calls
    of `complete_json`. These pin the two factors between such a call and what the
    provider sees: the attempts of the adapter and the retries of its client."""

    def test_a_call_is_at_most_two_attempts(self) -> None:
        assert llm._JSON_ATTEMPTS == 2

    @pytest.mark.parametrize("schema", REPLY_SCHEMAS)
    async def test_a_reply_that_never_validates_costs_two_completions_and_no_more(
        self, schema: type[pydantic.BaseModel]
    ) -> None:
        server = Server(completion("[1, 2, 3]"))

        answer = await ask(server, schema)

        assert answer is LlmError.INVALID_RESPONSE
        assert len(server.bodies) == llm._JSON_ATTEMPTS

    async def test_with_the_retries_of_the_client_a_call_is_at_most_six_requests(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The worst sequence: two transport failures and then a reply that does not
        validate, on both attempts. The client is built by `default()`, so the
        retry count is the one production runs with."""

        failures = [httpx.Response(500, json={"error": {"message": "busy"}})] * 2
        invalid = completion('{"name": ""}')
        server = Server(*failures, invalid, *failures, invalid, invalid)
        monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "test-key")
        built = llm.default()
        assert isinstance(built, OpenAiCompatibleLlm)

        client = built._client.with_options(
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(server))
        )

        # The client waits between retries; the wait is not what is tested.
        monkeypatch.setattr(client, "_calculate_retry_timeout", lambda *_: 0.0)

        answer = await OpenAiCompatibleLlm(client, model="test-model").complete_json(
            system="SYSTEM", user="USER", schema=Answer
        )

        assert answer is LlmError.INVALID_RESPONSE
        assert built._client.max_retries == 2
        assert len(server.bodies) == 6
