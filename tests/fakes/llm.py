import re
from collections.abc import Callable
from typing import override

import pydantic

from app.adapters.llm import ImplementsLlm
from app.adapters.llm import LlmError
from app.result import OnSuccess

type Reply = dict[str, object] | LlmError
type Handler = Callable[[str], Reply]

_EVENT_ID = re.compile(r"^Event (evt-[0-9a-f]+):", re.MULTILINE)

SCORE_SHEET = "_ScoreSheet"
GROUPS = "_Groups"
SUMMARY = "_ModelSummary"
VERDICT = "_Verdict"
TURNS = "_Turns"


def score_every_event(
    relevance: float = 0.7, topics: tuple[str, ...] = ("models",)
) -> Handler:
    """A ranking reply that gives every event named in the prompt the same score."""

    def handler(user: str) -> Reply:
        return {
            "scores": [
                {
                    "event_id": event_id,
                    "relevance": relevance,
                    "rationale": "scripted",
                    "topics": list(topics),
                }
                for event_id in _EVENT_ID.findall(user)
            ]
        }

    return handler


def always(reply: Reply) -> Handler:
    return lambda _user: reply


class LlmCall(pydantic.BaseModel):
    schema_name: str
    system: str
    user: str
    temperature: float


class ScriptedLlm(ImplementsLlm):
    """Stands at the same seam as the real adapter: the caller gets a validated model
    or an `LlmError`. One handler per reply schema decides the reply from the prompt;
    a reply that does not validate comes back as `INVALID_RESPONSE`, which is what the
    real adapter returns after its retries. Every call is recorded."""

    __slots__ = ("_handlers", "calls")

    def __init__(self) -> None:
        self.calls: list[LlmCall] = []

        self._handlers: dict[str, Handler] = {
            SCORE_SHEET: score_every_event(),
            GROUPS: always({}),
            SUMMARY: always(
                {"title": "A scripted headline", "summary": "Someone did something."}
            ),
            VERDICT: always({}),
            TURNS: always({}),
        }

    def on(self, schema_name: str, handler: Handler) -> None:
        self._handlers[schema_name] = handler

    def fail(self, schema_name: str, error: LlmError = LlmError.NETWORK) -> None:
        self._handlers[schema_name] = always(error)

    def fail_everything(self, error: LlmError = LlmError.NETWORK) -> None:
        for schema_name in list(self._handlers):
            self.fail(schema_name, error)

    def calls_for(self, schema_name: str) -> list[LlmCall]:
        return [call for call in self.calls if call.schema_name == schema_name]

    @override
    async def complete_json[M: pydantic.BaseModel](
        self,
        *,
        system: str,
        user: str,
        schema: type[M],
        temperature: float = 0.2,
    ) -> OnSuccess[M]:
        self.calls.append(
            LlmCall(
                schema_name=schema.__name__,
                system=system,
                user=user,
                temperature=temperature,
            )
        )

        handler = self._handlers.get(schema.__name__)

        if handler is None:
            return LlmError.INVALID_RESPONSE

        reply = handler(user)

        if isinstance(reply, LlmError):
            return reply

        try:
            return schema.model_validate(reply)
        except pydantic.ValidationError:
            return LlmError.INVALID_RESPONSE
