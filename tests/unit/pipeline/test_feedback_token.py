"""Properties and boundary values for the link tokens (FR7.2).

A token is accepted or refused for every possible text, so the tests state what must
hold for all tokens (round trip, any altered character is refused, one scope per
action) and let Hypothesis search for a counterexample. The expiry rule has one
boundary, tested one second either side. Forged tokens with a valid signature reach
the payload checks that a random text never passes.
"""

import base64
import hashlib
import hmac
import json
import string
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest
from hypothesis import assume
from hypothesis import example
from hypothesis import given
from hypothesis import strategies as st

from app.models import QuizQuestion
from app.pipeline import feedback_token
from app.pipeline.feedback_token import FeedbackClaims
from app.pipeline.feedback_token import FeedbackTokenError

SECRET = "unit-test-secret-0123456789"
NOW = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
EXPIRES = NOW + timedelta(days=14)
SCOPE = "feedback:more_like_this:evt-1:alpha:item-1"
BASE64URL = string.ascii_letters + string.digits + "-_"

secrets = st.text(min_size=1, max_size=40)
names = st.text(min_size=1, max_size=40)
# Whole seconds: `sign` goes through a float timestamp, which cannot hold microseconds
# for dates centuries ahead. `TestExpiry` covers the cut to seconds at a real date.
expiries = st.datetimes(
    min_value=datetime(2027, 1, 1),
    max_value=datetime(9000, 1, 1),
    timezones=st.just(UTC),
).map(lambda moment: moment.replace(microsecond=0))
ids_without_colon = st.text(
    alphabet=st.characters(exclude_characters=":", exclude_categories=["Cs"]),
    min_size=1,
    max_size=12,
)
ids_with_colon = st.text(alphabet="ab:", min_size=1, max_size=6)


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def forge(secret: str, body: bytes) -> str:
    """A token with a correct signature over any body, as someone holding the secret
    could make; `sign` only produces well-formed payloads."""

    text = _encode(body)
    signature = hmac.new(secret.encode(), text.encode(), hashlib.sha256).digest()

    return f"{text}.{_encode(signature)}"


def forge_payload(secret: str, payload: object) -> str:
    return forge(secret, json.dumps(payload).encode())


def token(scope: str = SCOPE, expires_at: datetime = EXPIRES) -> str:
    return feedback_token.sign(
        SECRET, digest_id="digest-1", expires_at=expires_at, scope=scope
    )


def verify(text: str, *, now: datetime = NOW, scope: str = SCOPE) -> object:
    return feedback_token.verify(SECRET, text, now=now, scope=scope)


@pytest.mark.requirement("FR7.2")
class TestRoundTrip:
    @given(secret=secrets, digest_id=names, scope=names, expires_at=expiries)
    def test_a_signed_token_verifies_with_the_same_secret_and_scope(
        self, secret: str, digest_id: str, scope: str, expires_at: datetime
    ) -> None:
        signed = feedback_token.sign(
            secret, digest_id=digest_id, expires_at=expires_at, scope=scope
        )

        claims = feedback_token.verify(secret, signed, now=NOW, scope=scope)

        assert claims == FeedbackClaims(digest_id=digest_id, expires_at=expires_at)

    @given(secret=secrets, other=secrets)
    def test_a_token_signed_with_another_secret_is_refused(
        self, secret: str, other: str
    ) -> None:
        assume(secret != other)

        signed = feedback_token.sign(
            secret, digest_id="digest-1", expires_at=EXPIRES, scope=SCOPE
        )

        refused = feedback_token.verify(other, signed, now=NOW, scope=SCOPE)

        assert refused is FeedbackTokenError.BAD_SIGNATURE

    @given(scope=names, other=names)
    def test_a_token_is_refused_for_any_other_scope(
        self, scope: str, other: str
    ) -> None:
        assume(scope != other)

        assert verify(token(scope), scope=other) is FeedbackTokenError.WRONG_SCOPE

    def test_an_empty_secret_refuses_even_a_token_signed_with_it(self) -> None:
        signed = feedback_token.sign(
            "", digest_id="digest-1", expires_at=EXPIRES, scope=SCOPE
        )

        refused = feedback_token.verify("", signed, now=NOW, scope=SCOPE)

        assert refused is FeedbackTokenError.NOT_CONFIGURED

    def test_the_token_has_two_unpadded_base64url_parts(self) -> None:
        body, signature = token().split(".")

        assert set(body + signature) <= set(BASE64URL)
        assert len(signature) == 43

        assert json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))) == {
            "digest_id": "digest-1",
            "exp": int(EXPIRES.timestamp()),
            "scope": SCOPE,
        }


@pytest.mark.requirement("FR7.2")
class TestAlteredToken:
    @given(data=st.data(), scope=names)
    def test_changing_any_character_is_refused(
        self, data: st.DataObject, scope: str
    ) -> None:
        signed = token(scope)
        position = data.draw(st.integers(0, len(signed) - 1))
        replacement = data.draw(st.sampled_from(BASE64URL + ".= "))
        assume(replacement != signed[position])
        altered = signed[:position] + replacement + signed[position + 1 :]

        assert isinstance(verify(altered, scope=scope), FeedbackTokenError)

    def test_changing_the_last_character_is_refused(self) -> None:
        signed = token()

        accepted = [
            character
            for character in BASE64URL
            if character != signed[-1]
            and not isinstance(verify(signed[:-1] + character), FeedbackTokenError)
        ]

        assert accepted == []

    def test_every_single_character_change_before_the_last_is_refused(self) -> None:
        signed = token()

        accepted = [
            (position, character)
            for position in range(len(signed) - 1)
            for character in BASE64URL + "."
            if character != signed[position]
            and not isinstance(
                verify(signed[:position] + character + signed[position + 1 :]),
                FeedbackTokenError,
            )
        ]

        assert accepted == []

    @given(data=st.data())
    def test_removing_or_adding_a_character_is_refused(
        self, data: st.DataObject
    ) -> None:
        signed = token()
        position = data.draw(st.integers(0, len(signed) - 1))
        shorter = signed[:position] + signed[position + 1 :]

        longer = (
            signed[:position]
            + data.draw(st.sampled_from(BASE64URL))
            + signed[position:]
        )

        assert isinstance(verify(shorter), FeedbackTokenError)
        assert isinstance(verify(longer), FeedbackTokenError)

    def test_padding_added_to_the_signature_is_refused(self) -> None:
        assert verify(token() + "=") is FeedbackTokenError.MALFORMED


@pytest.mark.requirement("FR7.2")
class TestExpiry:
    @pytest.mark.parametrize(
        ("seconds_before_expiry", "accepted"),
        [(3600, True), (1, True), (0, False), (-1, False), (-3600, False)],
    )
    def test_a_token_is_valid_until_the_second_it_expires(
        self, seconds_before_expiry: int, accepted: bool
    ) -> None:
        now = EXPIRES - timedelta(seconds=seconds_before_expiry)

        result = verify(token(), now=now)

        if accepted:
            assert result == FeedbackClaims(digest_id="digest-1", expires_at=EXPIRES)
        else:
            assert result is FeedbackTokenError.EXPIRED

    def test_the_expiry_is_cut_to_whole_seconds(self) -> None:
        signed = token(expires_at=EXPIRES + timedelta(microseconds=999_999))

        assert verify(signed, now=EXPIRES) is FeedbackTokenError.EXPIRED

        assert isinstance(
            verify(signed, now=EXPIRES - timedelta(microseconds=1)), FeedbackClaims
        )

    def test_an_expired_token_is_reported_as_expired_whatever_its_scope(self) -> None:
        result = verify(token(), now=EXPIRES, scope="another scope")

        assert result is FeedbackTokenError.EXPIRED


@pytest.mark.requirement("FR7.2")
class TestMalformedToken:
    @pytest.mark.parametrize(
        "text",
        [
            "",
            "no-dot",
            ".",
            ".c2ln",
            "a.b.c",
            "!!!!.c2ln",
            "Ym9keQ.!!!!",
            "Ym9keQ.c2lnb",  # A base64 length of 4n + 1 cannot be decoded.
            "Ym9ke.c2ln",
            "Ym9keQ==.c2ln",
            "Ym9k eQ.c2ln",
        ],
    )
    def test_a_text_that_is_not_two_base64url_parts_is_malformed(
        self, text: str
    ) -> None:
        assert verify(text) is FeedbackTokenError.MALFORMED

    def test_a_wrong_signature_over_a_valid_body_is_a_bad_signature(self) -> None:
        body = token().split(".")[0]

        assert (
            verify(f"{body}.{_encode(b'x' * 32)}") is FeedbackTokenError.BAD_SIGNATURE
        )

        assert verify(f"{body}.") is FeedbackTokenError.BAD_SIGNATURE

    @pytest.mark.parametrize(
        "payload",
        [
            "not an object",
            [],
            {},
            {"digest_id": "d", "exp": 4_000_000_000},
            {"digest_id": "", "exp": 4_000_000_000, "scope": SCOPE},
            {"digest_id": "d", "exp": 0, "scope": SCOPE},
            {"digest_id": "d", "exp": -5, "scope": SCOPE},
            {"digest_id": "d", "exp": "soon", "scope": SCOPE},
            {"digest_id": "d", "exp": 4_000_000_000, "scope": ""},
            {"digest_id": "d", "exp": 4_000_000_000, "scope": SCOPE, "admin": True},
        ],
    )
    def test_a_signed_payload_that_breaks_the_schema_is_malformed(
        self, payload: object
    ) -> None:
        assert verify(forge_payload(SECRET, payload)) is FeedbackTokenError.MALFORMED

    def test_a_signed_body_that_is_not_json_is_malformed(self) -> None:
        assert (
            verify(forge(SECRET, b"\xff\xfe not json")) is FeedbackTokenError.MALFORMED
        )

    def test_a_forged_well_formed_payload_verifies(self) -> None:
        forged = forge_payload(
            SECRET, {"digest_id": "d", "exp": 4_000_000_000, "scope": SCOPE}
        )

        assert verify(forged) == FeedbackClaims(
            digest_id="d", expires_at=datetime.fromtimestamp(4_000_000_000, tz=UTC)
        )

    @given(text=st.text(max_size=200))
    def test_any_text_is_refused_without_an_exception(self, text: str) -> None:
        assert isinstance(verify(text), FeedbackTokenError)

    @given(
        body=st.text(alphabet=BASE64URL, max_size=80),
        signature=st.text(alphabet=BASE64URL, max_size=50),
    )
    def test_any_token_shaped_text_is_refused_without_an_exception(
        self, body: str, signature: str
    ) -> None:
        assert isinstance(verify(f"{body}.{signature}"), FeedbackTokenError)

    @given(exp=st.integers(min_value=253_402_300_800, max_value=10**40))
    @example(exp=253_402_300_800)
    @example(exp=10**18)
    @example(exp=10**30)
    def test_a_signed_expiry_beyond_the_calendar_is_refused(self, exp: int) -> None:
        forged = forge_payload(SECRET, {"digest_id": "d", "exp": exp, "scope": SCOPE})

        assert isinstance(verify(forged), FeedbackTokenError)

    @given(exp=st.integers(min_value=1, max_value=253_402_300_799))
    @example(exp=253_402_300_799)
    def test_a_signed_expiry_inside_the_calendar_gives_a_value(self, exp: int) -> None:
        forged = forge_payload(SECRET, {"digest_id": "d", "exp": exp, "scope": SCOPE})

        result = verify(forged)

        if exp > NOW.timestamp():
            assert isinstance(result, FeedbackClaims)
        else:
            assert result is FeedbackTokenError.EXPIRED


@pytest.mark.requirement("FR7.2")
class TestScope:
    actions = st.tuples(
        ids_without_colon,
        st.none() | ids_without_colon,
        st.none() | ids_without_colon,
        st.none() | ids_without_colon,
    )

    @given(first=actions, second=actions)
    def test_two_actions_on_ids_without_a_colon_have_different_scopes(
        self,
        first: tuple[str, str | None, str | None, str | None],
        second: tuple[str, str | None, str | None, str | None],
    ) -> None:
        assume(first != second)

        assert feedback_token.feedback_scope(*first) != feedback_token.feedback_scope(
            *second
        )

    @given(
        first=st.tuples(ids_with_colon, ids_with_colon),
        second=st.tuples(ids_with_colon, ids_with_colon),
    )
    @example(first=("a:b", "c"), second=("a", "b:c"))
    def test_two_actions_on_ids_with_a_colon_have_different_scopes(
        self, first: tuple[str, str], second: tuple[str, str]
    ) -> None:
        assume(first != second)

        assert feedback_token.feedback_scope(
            "mute_source", first[0], first[1], None
        ) != feedback_token.feedback_scope("mute_source", second[0], second[1], None)

    def test_a_missing_id_and_an_empty_id_are_the_same_target(self) -> None:
        assert feedback_token.feedback_scope(
            "pin_thread", "evt-1", None, None
        ) == feedback_token.feedback_scope("pin_thread", "evt-1", "", "")

    def test_the_scope_names_signal_event_source_and_item_in_order(self) -> None:
        assert (
            feedback_token.feedback_scope("more_like_this", "evt-1", "alpha", "item-1")
            == SCOPE
        )

    @given(
        first=st.tuples(st.sampled_from(QuizQuestion), ids_with_colon),
        second=st.tuples(st.sampled_from(QuizQuestion), ids_with_colon),
    )
    def test_two_quiz_answers_have_different_scopes(
        self, first: tuple[QuizQuestion, str], second: tuple[QuizQuestion, str]
    ) -> None:
        assume(first != second)

        assert feedback_token.quiz_scope(
            first[0].value, first[1]
        ) != feedback_token.quiz_scope(second[0].value, second[1])

    @given(question=st.sampled_from(QuizQuestion), answer=st.text(max_size=20))
    @example(question=QuizQuestion.TOPICS, answer="%")
    @example(question=QuizQuestion.TOPICS, answer="a:b")
    def test_a_quiz_scope_is_never_a_feedback_scope(
        self, question: QuizQuestion, answer: str
    ) -> None:
        scope = feedback_token.quiz_scope(question.value, answer)

        assert scope.startswith(f"quiz:{question.value}:")
        assert scope.count(":") == 2

    @pytest.mark.parametrize(
        ("answer", "written"),
        [("more", "more"), ("a:b", "a%3Ab"), ("50%", "50%25"), ("%3A", "%253A")],
    )
    def test_a_colon_or_percent_sign_in_a_field_is_written_as_an_escape(
        self, answer: str, written: str
    ) -> None:
        assert feedback_token.quiz_scope("length", answer) == f"quiz:length:{written}"
