# NOTE: The code in a login mail, for a reader whose mail opens in another browser.
#
# It is typed into the page that asked, and only there: its MAC covers the nonce in the
# cookie of that browser, so a code read over a shoulder or in a copy of the mail opens
# nothing elsewhere. Eight of these twenty letters (RFC 8628, section 6.1: no vowels, so
# no words, and none that looks like a digit) are 34 bits. Each mail allows a handful of
# attempts and the mails are limited too, so guessing for a day at every limit finds one
# code in some hundred thousand days.

import secrets

from app import keys
from app.keys import Keyrings
from app.web import tokens

_LETTERS = "BCDFGHJKLMNPQRSTVWXZ"
_LENGTH = 8


def new() -> str:
    return "".join(secrets.choice(_LETTERS) for _ in range(_LENGTH))


def shown(code: str) -> str:
    return f"{code[: _LENGTH // 2]}-{code[_LENGTH // 2 :]}"


def read(text: str) -> str:
    """What was typed, without the dash, spaces and small letters. Empty when it cannot
    be a code."""

    code = "".join(text.upper().split()).replace("-", "")

    return code if len(code) == _LENGTH and set(code) <= set(_LETTERS) else ""


def _message(code: str, nonce: str) -> str:
    return "\n".join(("login code", tokens.digest(nonce), code))


def mac(keyrings: Keyrings, code: str, nonce: str) -> str:
    # A plain hash of so few bits could be tried out by whoever reads the table.
    return keys.mac(keyrings.rate_limit[0], _message(code, nonce))


def macs(keyrings: Keyrings, code: str, nonce: str) -> tuple[str, ...]:
    return keys.macs(keyrings.rate_limit, _message(code, nonce))
