"""QA6a: looking for the service's secrets in everything the service puts out.

`tests/test.env` gives every secret setting a canary: a value that occurs nowhere
else, so that finding it in a log record, an email, a response, a stored row or the
preview file proves a leak and a search that finds nothing has something to miss.

Each secret setting lets its holder do something as the owner or the service:

- `DEEPSEEK_API_KEY`, the API key of the model provider: spends the owner's credit.
- `RESEND_API_KEY`, the API key of the email provider: sends mail as the owner's
  domain.
- `OWNER_TOKEN`, the bearer token of the owner API: changes sources and preferences
  and starts runs.
- `FEEDBACK_SECRET`, the signing key of the link tokens: forges any link of any
  digest.
- `XIAOHONGSHU_COOKIE` and `X_COOKIE`, the session cookies of the owner's accounts:
  act as the owner on the platform.
- `LLM_API_KEY` and `REDDIT_CLIENT_SECRET`, the version 4 credentials of the model
  provider and of Reddit.
- `SECRET_KEYS` and `EMAIL_HMAC_KEYS`: forge email links and CSRF tokens, and tell
  which address a stored hash belongs to.
- `RESEND_WEBHOOK_SECRETS`: forges bounce reports. `OPERATOR_TOKENS`: pauses delivery.

`DATABASE_URL` is one as well. It is not set in the test run, so it has no canary; its
redaction is tested in `tests/unit/test_redaction.py`.

The other settings are not: addresses, names, an hour, a path. `OWNER_EMAIL` is
personal and is in every email by design.

A token signed with `FEEDBACK_SECRET` is not the secret, and the emails are full of
them. A canary in what a client sent is not a leak when the response repeats it to
that client (a confirm page shows the fields of its link), so the response check
takes the request and sets aside the canaries already in it.

The search looks for each canary as it is, percent-encoded, with HTML or JSON
escapes, in hexadecimal, and in base64 wherever it starts inside the encoded bytes,
which is how it looks inside `Basic` credentials or a token built from it. A cookie
setting holds several cookies; each value is a canary of its own, because an error
about one cookie quotes that cookie and not the header."""

import base64
import functools
import html
import json
import logging
import math
import re
from collections.abc import Iterable
from collections.abc import Mapping
from urllib.parse import quote
from urllib.parse import unquote

from app import logging as app_logging
from app import settings
from app.adapters.database import ImplementsDatabase

SECRET_SETTINGS = (
    "DEEPSEEK_API_KEY",
    "RESEND_API_KEY",
    "OWNER_TOKEN",
    "FEEDBACK_SECRET",
    "XIAOHONGSHU_COOKIE",
    "X_COOKIE",
    "LLM_API_KEY",
    "REDDIT_CLIENT_SECRET",
    "SECRET_KEYS",
    "EMAIL_HMAC_KEYS",
    "RESEND_WEBHOOK_SECRETS",
    "OPERATOR_TOKENS",
)
# A setting whose name has one of these words is taken to be a secret until this
# module says otherwise; `tests/unit/test_secrets.py` compares.
SECRET_WORDS = ("KEY", "TOKEN", "SECRET", "COOKIE", "PASSWORD", "CREDENTIAL")
# The reference of an approval, which is logged, and a list of public words.
NOT_SECRET = frozenset({"COOKIE_SOURCES_APPROVED", "RESEARCH_FIELD_KEYWORDS"})
_CANARY = re.compile(r"canary-[a-z0-9-]+")


def canaries() -> dict[str, str]:
    """Every canary of the current settings, by a label that names its setting."""

    found: dict[str, str] = {}

    for name in SECRET_SETTINGS:
        setting = getattr(settings, name)
        value = ",".join(setting) if isinstance(setting, tuple) else str(setting)
        parts = _CANARY.findall(value)

        if len(parts) <= 1:
            found[name] = value
        else:
            found.update({f"{name}[{index}]": part for index, part in enumerate(parts)})

    return {label: value for label, value in found.items() if value != ""}


def _base64_cores(value: bytes) -> set[str]:
    """What base64 makes of `value` at each of the three positions it can have in
    a longer run of bytes, without the characters that depend on its neighbours."""

    cores: set[str] = set()

    for before in range(3):
        encoded = base64.b64encode(b"\0" * before + value).decode()
        start = math.ceil(before * 8 / 6)
        end = (before + len(value)) * 8 // 6
        core = encoded[start:end]
        cores.update({core, core.replace("+", "-").replace("/", "_")})

    return cores


def spellings(value: str) -> set[str]:
    """The forms the search looks for one canary in."""

    raw = value.encode()

    return {
        value,
        quote(value, safe=""),
        html.escape(value, quote=True),
        json.dumps(value)[1:-1],
        raw.hex(),
        raw.hex().upper(),
        *_base64_cores(raw),
    } - {""}


@functools.cache
def _needles(found: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    """Every spelling of every canary with its label. The settings rarely change
    during a run of the tests and the search is made for every log record."""

    return tuple(
        (label, spelling) for label, value in found for spelling in spellings(value)
    )


def find(text: str) -> list[str]:
    """The labels of the canaries that are in `text` in any spelling. The text is
    also searched with its percent-encoding and its HTML escapes undone, which finds
    a canary that was encoded only in part."""

    haystacks = {text, unquote(text), html.unescape(text)}

    hits = {
        label
        for label, spelling in _needles(tuple(canaries().items()))
        if any(spelling in haystack for haystack in haystacks)
    }

    return [label for label in canaries() if label in hits]


def _flat(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")

    return str(value)


class Watch:
    """Collects what was found, with where. A test, or the fixture that watches
    every system and API test, asks for `findings` at the end."""

    def __init__(self) -> None:
        self.findings: list[str] = []
        self.searched: dict[str, int] = {}
        self._formatter = app_logging._JsonFormatter()

    def text(self, channel: str, where: str, text: str) -> None:
        self.searched[channel] = self.searched.get(channel, 0) + 1
        self.findings.extend(f"{label} in {channel} ({where})" for label in find(text))

    def log_record(self, record: logging.LogRecord) -> None:
        """The line the service writes for the record: its formatter decides what
        of the message, the extra fields and the traceback reaches the log."""

        self.text("log", f"{record.name}: {record.msg}", self._formatter.format(record))

    def email(self, *, subject: str, html: str, text: str, headers: str = "") -> None:
        self.text("email", "subject", subject)
        self.text("email", "html part", html)
        self.text("email", "text part", text)
        self.text("email", "headers", headers)

    def response(
        self,
        *,
        request: str,
        status: int,
        headers: Mapping[str, str],
        body: str,
        sent: str,
    ) -> None:
        """`sent` is everything the client sent. A canary in it is the client's own
        and is not reported when the response repeats it."""

        own = set(find(sent))

        answer = "\n".join(
            [*(f"{name}: {value}" for name, value in headers.items()), body]
        )

        self.searched["response"] = self.searched.get("response", 0) + 1

        self.findings.extend(
            f"{label} in response ({request} -> {status})"
            for label in find(answer)
            if label not in own
        )

    async def database(self, database: ImplementsDatabase) -> None:
        """Every column of every row of every table."""

        tables = await database.fetch_all(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )

        for table in tables:
            name = str(table["name"])

            for row in await database.fetch_all(f'SELECT * FROM "{name}"'):
                self.text(
                    "database",
                    f"table {name}",
                    "\n".join(_flat(value) for value in row.values()),
                )

    def printed(self, where: str, lines: Iterable[str]) -> None:
        self.text("output", where, "\n".join(lines))
