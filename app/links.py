# NOTE: Tokens of the links in an email.
#
# A token is base64url without padding of `<body><tag>`. The tag is the first 16 bytes
# of HMAC-SHA-256 over the body. The body has fixed fields in a fixed order, so equal
# claims give equal bytes, which the delivery needs: a retried batch has to be the same
# as the first. The layout and the codes below are the contract; links already sent
# depend on them, so a code is never given to another meaning.
#
#     1  purpose                     all
#     4  id of the signing key       all
#     .  user id                     all
#     2  local date of the delivery  not in unsubscribe
#     4  expiry, Unix                not in unsubscribe
#     .  signal, event id, tag of the source     feedback
#     .  question, answer                        quiz
#
# An id is one byte of length and its text, or a zero and the 16 bytes of a UUID, which
# is what the service makes. A digest has some thirty links, and mail programs cut a
# long message, so their size counts.
#
# In a link the token is followed by a dot and the language of the email, so that the
# page needs no look at the account, which counts when a mail scanner opens every link
# of every email. The language is not signed: it chooses between two texts.
#
# An unsubscribe link has no expiry and names no delivery: it has to work for as long as
# somebody keeps the email. A token proves only that this service wrote the link.
# Whether the user is active and owns the delivery is for the caller to check.

import base64
import binascii
import hashlib
import hmac
import re
import uuid
from collections.abc import Mapping
from datetime import UTC
from datetime import date as date_type
from datetime import datetime
from typing import override

from pydantic import Field

from app import keys
from app.keys import DerivedKey
from app.keys import Keyring
from app.models import FeedbackSignal
from app.models import Model
from app.models import QuizQuestion
from app.models import ReaderLanguage
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error

_FEEDBACK = 1
_QUIZ = 2
_UNSUBSCRIBE = 3
_PURPOSES = frozenset({_FEEDBACK, _QUIZ, _UNSUBSCRIBE})
_SIGNALS = {
    FeedbackSignal.MORE_LIKE_THIS: 1,
    FeedbackSignal.LESS_LIKE_THIS: 2,
    FeedbackSignal.MUTE_SOURCE: 3,
}
_QUESTIONS = {
    QuizQuestion.TOPICS: 1,
    QuizQuestion.FEWER_TOPICS: 2,
    QuizQuestion.LENGTH: 3,
}
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
# Far above any token written here; longer input is refused before it is decoded.
_MAX_TOKEN_LENGTH = 1_024
# Of the path and the token of a link in a story, when the ids are UUIDs.
MAX_FEEDBACK_LINK_LENGTH = 113
_LANGUAGES = {language.value: language for language in ReaderLanguage}
_KEY_LENGTH = 4
_TAG_LENGTH = 16
_SOURCE_TAG_LENGTH = 4
_NO_SOURCE = "00" * _SOURCE_TAG_LENGTH
_UUID_LENGTH = 16
_FIRST_DAY = date_type(2020, 1, 1).toordinal()


class LinkError(ServiceError):
    MALFORMED = "malformed"
    BAD_SIGNATURE = "bad_signature"
    WRONG_PURPOSE = "wrong_purpose"
    EXPIRED = "expired"

    @override
    def service(self) -> str:
        return "links"


class _ActionClaims(Model):
    """What a link in one email does for its reader. `expires_at` counts in whole
    seconds."""

    user_id: str = Field(min_length=1)
    local_date: date_type
    expires_at: datetime

    @property
    def delivery_id(self) -> str:
        return f"{self.user_id}:{self.local_date.isoformat()}"


class FeedbackClaims(_ActionClaims):
    signal: FeedbackSignal
    event_id: str = Field(min_length=1)
    # Of `source_tag`; empty when the story has no source to learn about.
    source_tag: str = ""


class QuizClaims(_ActionClaims):
    question: QuizQuestion
    answer: str = Field(min_length=1)


type ActionClaims = FeedbackClaims | QuizClaims


def source_tag(source_id: str) -> str:
    """A short name for a source, to be compared with those of the sources there are.
    Two of some hundred sources share one in fewer than one case of 800,000."""

    return hashlib.sha256(source_id.encode()).digest()[:_SOURCE_TAG_LENGTH].hex()


def _to_base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _from_base64url(text: str) -> bytes | None:
    if _BASE64URL.fullmatch(text) is None or len(text) % 4 == 1:
        return None

    try:
        decoded = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except binascii.Error:
        # NOTE: The base64 module has no non-raising decoder.
        return None

    # NOTE: The last character can carry spare bits that the decoder ignores. Only the
    # spelling written here is a token, so one token has one text.
    return decoded if _to_base64url(decoded) == text else None


def _as_uuid(text: str) -> bytes | None:
    try:
        parsed = uuid.UUID(text)
    except ValueError:
        # NOTE: The uuid module has no parser that does not raise.
        return None

    return parsed.bytes if str(parsed) == text else None


def _packed_id(text: str) -> bytes:
    as_uuid = _as_uuid(text)

    if as_uuid is not None:
        return b"\0" + as_uuid

    raw = text.encode()

    # NOTE: A longer id fails here with an error, as `bytes` holds no number above 255.
    return bytes([len(raw)]) + raw


class _Reader:
    """Takes a body apart. After a field that is not there, `is_whole` stays false."""

    __slots__ = ("_data", "_is_short", "_position")

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._position = 0
        self._is_short = False

    @property
    def is_whole(self) -> bool:
        return not self._is_short and self._position == len(self._data)

    def take(self, length: int) -> bytes:
        taken = self._data[self._position : self._position + length]
        self._position += length
        self._is_short = self._is_short or len(taken) < length

        return taken

    def number(self, length: int) -> int:
        return int.from_bytes(self.take(length))

    def id(self) -> str:
        length = self.number(1)

        if length > 0:
            return self.take(length).decode(errors="replace")

        raw = self.take(_UUID_LENGTH)

        return str(uuid.UUID(bytes=raw)) if len(raw) == _UUID_LENGTH else ""


def _head(purpose: int, key: DerivedKey, user_id: str) -> bytes:
    return bytes([purpose]) + bytes.fromhex(key.id) + _packed_id(user_id)


def _tag(key: DerivedKey, body: bytes) -> bytes:
    return hmac.digest(key.value, body, hashlib.sha256)[:_TAG_LENGTH]


def _signed(key: DerivedKey, body: bytes) -> str:
    return _to_base64url(body + _tag(key, body))


def _body(key: DerivedKey, claims: ActionClaims) -> bytes:
    when = (claims.local_date.toordinal() - _FIRST_DAY).to_bytes(2) + int(
        claims.expires_at.timestamp()
    ).to_bytes(4)

    match claims:
        case FeedbackClaims():
            return (
                _head(_FEEDBACK, key, claims.user_id)
                + when
                + bytes([_SIGNALS[claims.signal]])
                + _packed_id(claims.event_id)
                + bytes.fromhex(claims.source_tag or _NO_SOURCE)
            )
        case _:
            return (
                _head(_QUIZ, key, claims.user_id)
                + when
                + bytes([_QUESTIONS[claims.question]])
                + _packed_id(claims.answer)
            )


def _verified_body(ring: Keyring, token: str, *, purpose: int) -> OnSuccess[bytes]:
    if len(token) > _MAX_TOKEN_LENGTH:
        return LinkError.MALFORMED

    data = _from_base64url(token)

    if data is None or len(data) <= 1 + _KEY_LENGTH + _TAG_LENGTH:
        return LinkError.MALFORMED

    body, tag = data[:-_TAG_LENGTH], data[-_TAG_LENGTH:]
    key = keys.find(ring, body[1 : 1 + _KEY_LENGTH].hex())

    if key is None or not hmac.compare_digest(_tag(key, body), tag):
        return LinkError.BAD_SIGNATURE

    if body[0] != purpose:
        return LinkError.WRONG_PURPOSE if body[0] in _PURPOSES else LinkError.MALFORMED

    return body


def _named[T](codes: Mapping[T, int], code: int) -> T | None:
    return next((name for name, known in codes.items() if known == code), None)


def _action_of(purpose: int, body: bytes) -> ActionClaims | None:
    reader = _Reader(body)
    reader.take(1 + _KEY_LENGTH)
    user_id = reader.id()
    day = _FIRST_DAY + reader.number(2)
    expires_at = datetime.fromtimestamp(reader.number(4), tz=UTC)
    code = reader.number(1)
    subject = reader.id()
    source = reader.take(_SOURCE_TAG_LENGTH).hex() if purpose == _FEEDBACK else ""
    signal = _named(_SIGNALS, code)
    question = _named(_QUESTIONS, code)

    if not reader.is_whole or "" in {user_id, subject}:
        return None

    local_date = date_type.fromordinal(day)

    if purpose == _FEEDBACK and signal is not None:
        return FeedbackClaims(
            user_id=user_id,
            local_date=local_date,
            expires_at=expires_at,
            signal=signal,
            event_id=subject,
            source_tag="" if source == _NO_SOURCE else source,
        )

    if purpose == _QUIZ and question is not None:
        return QuizClaims(
            user_id=user_id,
            local_date=local_date,
            expires_at=expires_at,
            question=question,
            answer=subject,
        )

    return None


def sign_action(key: DerivedKey, claims: ActionClaims) -> str:
    """The caller picks the key: the first of the ring, or the one a delivery was
    pinned to, which `keys.find` looks up."""

    return _signed(key, _body(key, claims))


def sign_unsubscribe(key: DerivedKey, user_id: str) -> str:
    return _signed(key, _head(_UNSUBSCRIBE, key, user_id))


def with_language(token: str, language: ReaderLanguage) -> str:
    return f"{token}.{language.value}"


def split_language(given: str) -> tuple[str, ReaderLanguage | None]:
    """All of `given` is the token when no known language follows it, so that a link
    with something else at its end is refused."""

    token, _, name = given.partition(".")
    language = _LANGUAGES.get(name)

    return (given, None) if language is None else (token, language)


def verify_action[C: (FeedbackClaims, QuizClaims)](
    ring: Keyring, token: str, *, kind: type[C], now: datetime
) -> OnSuccess[C]:
    purpose = _FEEDBACK if kind is FeedbackClaims else _QUIZ
    verified = _verified_body(ring, token, purpose=purpose)

    if is_error(verified):
        return verified

    claims = _action_of(purpose, verified)

    if not isinstance(claims, kind):
        return LinkError.MALFORMED

    return LinkError.EXPIRED if claims.expires_at <= now else claims


def verify_unsubscribe(ring: Keyring, token: str) -> OnSuccess[str]:
    """The user id. There is no check of a delivery and no expiry."""

    verified = _verified_body(ring, token, purpose=_UNSUBSCRIBE)

    if is_error(verified):
        return verified

    reader = _Reader(verified)
    reader.take(1 + _KEY_LENGTH)
    user_id = reader.id()

    return user_id if reader.is_whole and user_id != "" else LinkError.MALFORMED
