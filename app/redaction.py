# NOTE: Takes the service's secrets out of text that leaves it.
#
# The service never writes a secret into a log line or a record itself. Others do: a
# provider that answers a refused request with the headers it was sent, a client library
# whose exception quotes the header it could not send, a browser that names the cookie
# it could not set. That text reaches the log with the exception and the database with
# the run record, which every operator can read.
#
# `redact` is therefore applied at the two places where text leaves: the log formatter,
# for every line whoever wrote it, and the two places that store the text of an
# exception. It replaces a secret as it is written in the settings. It does not find one
# that was encoded on the way (base64, percent-encoding).

import json
import re
from collections.abc import Iterator
from urllib.parse import unquote

from app import settings

_WHOLE = (
    "RESEND_API_KEY",
    "LLM_API_KEY",
    "REDDIT_CLIENT_SECRET",
    "OIDC_CLIENT_SECRET",
)
# Settings that hold several secrets, each of which is replaced by itself.
_LISTS = (
    "SECRET_KEYS",
    "EMAIL_HMAC_KEYS",
    "RESEND_WEBHOOK_SECRETS",
    "OPERATOR_TOKENS",
)
# A cookie setting holds several `name=value` pairs. An error about one cookie quotes
# that pair alone, so each value is replaced by itself.
_COOKIES = ("XIAOHONGSHU_COOKIE", "X_COOKIE")
# A shorter cookie value ("1", "en") is a word of ordinary text and no secret.
_MIN_LENGTH = 8


# The package whose exceptions quote values of the statement: the row that breaks a
# constraint, and so an address, or an argument of the wrong type.
_DATABASE_DRIVER = "asyncpg"
# What such an exception says about the schema alone.
_SCHEMA_FACTS = ("sqlstate", "table_name", "column_name", "constraint_name")


def _database_secrets() -> list[tuple[str, str]]:
    """The address as a whole and its password alone, as written and decoded: a driver
    quotes the one, a server the other."""

    url = settings.DATABASE_URL
    credentials = url.partition("://")[2].rpartition("@")[0]
    password = credentials.partition(":")[2]

    return [(value, "DATABASE_URL") for value in {url, password, unquote(password)}]


def _secrets() -> list[tuple[str, str]]:
    found = [(str(getattr(settings, name)), name) for name in _WHOLE]
    found.extend(_database_secrets())

    for name in _LISTS:
        found.extend((str(value), name) for value in getattr(settings, name))

    for name in _COOKIES:
        for pair in str(getattr(settings, name)).split(";"):
            _, _, value = pair.strip().partition("=")
            found.append((value, name))

    # The longest first, so that a secret that contains another is replaced whole.
    return sorted(
        ((value, name) for value, name in found if len(value) >= _MIN_LENGTH),
        key=lambda secret: -len(secret[0]),
    )


def redact(text: str) -> str:
    """`text` with `[NAME_OF_THE_SETTING]` in the place of each secret, also where
    the secret is written with the escapes of a JSON string."""

    for value, name in _secrets():
        text = text.replace(value, f"[{name}]")
        text = text.replace(json.dumps(value, ensure_ascii=False)[1:-1], f"[{name}]")

    return text


def _related(
    error: BaseException | None, seen: dict[int, BaseException]
) -> Iterator[BaseException]:
    """The exception and all that its traceback can show."""

    if error is None or id(error) in seen:
        return

    seen[id(error)] = error
    yield error
    yield from _related(error.__cause__, seen)
    yield from _related(error.__context__, seen)

    if isinstance(error, BaseExceptionGroup):
        for member in error.exceptions:
            yield from _related(member, seen)


def without_values(text: str, error: BaseException | None) -> str:
    """The traceback of `error`, or a message that has its `repr`, with the names of the
    schema in the place of what the database driver wrote."""

    for related in _related(error, {}):
        lines = str(related).splitlines()

        if type(related).__module__.partition(".")[0] != _DATABASE_DRIVER or not lines:
            continue

        facts = [
            f"{name}={value}"
            for name in _SCHEMA_FACTS
            if (value := getattr(related, name, None)) is not None
        ]

        # NOTE: The traceback of a group puts a margin before every line.
        written = r"[\s|]*".join(re.escape(line) for line in lines)
        shown = " ".join(["[not shown]", *facts])
        name = type(related).__name__
        text = text.replace(repr(related), f"{name}({shown})")
        text = shown.join(re.split(written, text))

    return text
