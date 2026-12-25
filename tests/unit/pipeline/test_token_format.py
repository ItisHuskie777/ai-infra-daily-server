"""The exact text of tokens and scopes.

Written after mutation analysis of `feedback_token.py`. The round-trip properties pass
for any encoding that `sign` and `verify` agree on, so a mutant that changed both sides
the same way survived. A token sent in an email on Monday must still verify after a
deployment on Tuesday, which makes the format itself something to pin."""

import base64
import json
from datetime import UTC
from datetime import datetime

import pytest

from app.pipeline import feedback_token
from app.pipeline.feedback_token import FeedbackTokenError

pytestmark = pytest.mark.requirement("FR7.2")

_SECRET = "a-secret-for-the-format-tests"  # A test value.
_NOW = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)


class TestEncoding:
    @pytest.mark.parametrize(
        ("data", "text"),
        [
            (b"\x00\x00\x00", "AAAA"),
            # The encoding ends in the letter X, which is not padding.
            (b"\x00\x00\x17", "AAAX"),
            (b"\x17", "Fw"),
            (b"\xff\xfe", "__4"),
        ],
    )
    def test_base64url_drops_the_padding_and_nothing_else(
        self, data: bytes, text: str
    ) -> None:
        assert feedback_token._to_base64url(data) == text
        assert feedback_token._from_base64url(text) == data

    def test_the_body_of_a_token_is_compact_json(self) -> None:
        token = feedback_token.sign(
            _SECRET,
            digest_id="d1",
            expires_at=datetime(2026, 11, 16, 9, 0, tzinfo=UTC),
            scope="quiz:length:more",
        )

        body = token.split(".")[0]
        decoded = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))

        assert (
            decoded
            == json.dumps(
                {"digest_id": "d1", "exp": 1794819600, "scope": "quiz:length:more"},
                separators=(",", ":"),
            ).encode()
        )


class TestScopeText:
    def test_a_missing_field_is_written_as_nothing(self) -> None:
        assert (
            feedback_token.feedback_scope("pin_thread", "evt-1", None, None)
            == "feedback:pin_thread:evt-1::"
        )

    def test_every_field_missing_still_has_four_separators(self) -> None:
        assert (
            feedback_token.feedback_scope("mute_source", None, None, None)
            == "feedback:mute_source:::"
        )


class TestWhichErrorAMalformedTokenGives:
    @pytest.mark.parametrize(
        "token",
        ["no-dot-at-all", "abcd", "", ".", ".signature", "a.b.c", "a b.c", "####.c"],
    )
    def test_a_token_that_is_not_two_base64_parts_is_malformed(
        self, token: str
    ) -> None:
        result = feedback_token.verify(
            _SECRET, token, now=_NOW, scope="quiz:length:more"
        )

        assert result is FeedbackTokenError.MALFORMED

    @pytest.mark.parametrize("token", ["AAAA.AAAA", "AAAA."])
    def test_two_well_formed_parts_with_a_wrong_signature_are_a_bad_signature(
        self, token: str
    ) -> None:
        """An empty signature is well-formed base64 of no bytes, so it is a wrong
        signature and not a malformed token."""

        result = feedback_token.verify(
            _SECRET, token, now=_NOW, scope="quiz:length:more"
        )

        assert result is FeedbackTokenError.BAD_SIGNATURE
