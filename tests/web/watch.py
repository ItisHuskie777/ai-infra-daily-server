"""Makes every test of a package a test of the log: each record the service writes while
the test runs is searched for the service's secrets, for the tokens and cookies the test
handled, and for anything with the form of an email address."""

import logging
import re
from collections.abc import AsyncGenerator
from collections.abc import Callable
from typing import override

import pytest

from app import logging as service_logging
from tests.instrumentation import secrets

ADDRESS = re.compile(r"[^\s\"'<>]+@[^\s\"'<>]+\.[a-z]+")


class Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.setFormatter(service_logging._JsonFormatter())
        self.lines: list[str] = []

    @override
    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def leaks(lines: list[str], private: set[str]) -> list[str]:
    text = "\n".join(lines)

    return [
        *secrets.find(text),
        *ADDRESS.findall(text),
        *(value for value in private if len(value) >= 8 and value in text),
    ]


@pytest.fixture
async def log() -> AsyncGenerator[Lines]:
    handler = Lines()
    root = logging.getLogger()
    service = logging.getLogger("app")
    level = service.level
    root.addHandler(handler)
    service.setLevel(logging.DEBUG)

    yield handler

    service.setLevel(level)
    root.removeHandler(handler)


type Leaks = Callable[[list[str], set[str]], list[str]]
