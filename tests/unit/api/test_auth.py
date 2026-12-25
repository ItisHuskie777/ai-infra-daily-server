"""A decision table for the owner check (S3): every combination of header shape and
token state has one row.

The check has two conditions, the configured token and the header, and few values
of each matter, so the table is small enough to write out in full.
"""

from datetime import UTC
from datetime import datetime

import pytest
from fastapi import HTTPException

from app import settings
from app.api import auth
from app.pipeline import feedback_token

TOKEN = settings.OWNER_TOKEN


@pytest.mark.requirement("S3")
class TestIsOwner:
    def test_the_right_token_after_bearer_is_the_owner(self) -> None:
        assert auth._is_owner(f"Bearer {TOKEN}") is True

    @pytest.mark.parametrize(
        "header",
        [
            "",
            "Bearer",
            "Bearer ",
            TOKEN,
            f"Basic {TOKEN}",
            f"bearer {TOKEN}",
            f"BEARER {TOKEN}",
            f"Bearer{TOKEN}",
            f"Bearer  {TOKEN}",
            f" Bearer {TOKEN}",
            f"Bearer {TOKEN} ",
            f"Bearer {TOKEN}x",
            f"Bearer {TOKEN[:-1]}",
            f"Bearer x{TOKEN}",
            f"Bearer {TOKEN[1:]}",
            f"Bearer {TOKEN.upper()}",
            "Bearer wrong-token",
            f"Bearer {TOKEN}\x00",
            "Bearer é",
        ],
    )
    def test_any_other_header_is_refused(self, header: str) -> None:
        assert auth._is_owner(header) is False

    @pytest.mark.parametrize("header", ["", "Bearer ", "Bearer", "Bearer x"])
    def test_an_empty_owner_token_refuses_every_header(
        self, monkeypatch: pytest.MonkeyPatch, header: str
    ) -> None:
        monkeypatch.setattr(settings, "OWNER_TOKEN", "")

        assert auth._is_owner(header) is False

    def test_a_changed_owner_token_is_the_one_compared(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "OWNER_TOKEN", "another-token")

        assert auth._is_owner("Bearer another-token") is True
        assert auth._is_owner(f"Bearer {TOKEN}") is False


@pytest.mark.requirement("S3")
class TestRequireOwner:
    async def test_the_owner_passes(self) -> None:
        assert await auth.require_owner(f"Bearer {TOKEN}") is None

    async def test_anyone_else_gets_401_and_a_log_line_without_the_header(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING"), pytest.raises(HTTPException) as refused:
            await auth.require_owner("Bearer secret-guess")

        assert refused.value.status_code == 401
        assert refused.value.detail == "unauthorised"
        assert caplog.messages == ["Owner API request refused."]
        assert "secret-guess" not in caplog.text


def _link_token(secret: str, scope: str) -> str:
    return feedback_token.sign(
        secret,
        digest_id="dig-1",
        expires_at=datetime(2026, 12, 31, tzinfo=UTC),
        scope=scope,
    )


_NOW = datetime(2026, 12, 3, tzinfo=UTC)
_SCOPES = [
    feedback_token.feedback_scope("more_like_this", "evt-1", "alpha", "item-1"),
    feedback_token.feedback_scope("mute_source", None, "alpha", None),
    feedback_token.quiz_scope("depth", "expert"),
]


@pytest.mark.requirement("S3b")
class TestTheTwoKindsOfToken:
    """The check of each kind against a value of the other, without the routes."""

    @pytest.mark.parametrize("scope", _SCOPES)
    def test_a_signed_link_token_is_not_the_owner(self, scope: str) -> None:
        token = _link_token(settings.FEEDBACK_SECRET, scope)

        assert auth._is_owner(f"Bearer {token}") is False

    @pytest.mark.parametrize("scope", _SCOPES)
    def test_the_owner_token_does_not_verify_as_a_link_token(self, scope: str) -> None:
        verified = feedback_token.verify(
            settings.FEEDBACK_SECRET, TOKEN, now=_NOW, scope=scope
        )

        assert verified is feedback_token.FeedbackTokenError.MALFORMED

    @pytest.mark.parametrize("scope", _SCOPES)
    def test_a_token_signed_with_the_owner_token_has_a_bad_signature(
        self, scope: str
    ) -> None:
        forged = _link_token(TOKEN, scope)

        verified = feedback_token.verify(
            settings.FEEDBACK_SECRET, forged, now=_NOW, scope=scope
        )

        assert verified is feedback_token.FeedbackTokenError.BAD_SIGNATURE

    @pytest.mark.parametrize("scope", _SCOPES)
    def test_one_value_in_both_settings_still_keeps_the_kinds_apart(
        self, monkeypatch: pytest.MonkeyPatch, scope: str
    ) -> None:
        """The separation must not rest on the operator choosing two values. With
        one value in both settings a link token is still a signature and the owner
        token is still the value itself, so neither passes the other's check."""

        monkeypatch.setattr(settings, "FEEDBACK_SECRET", TOKEN)
        token = _link_token(settings.FEEDBACK_SECRET, scope)

        assert feedback_token.verify(TOKEN, token, now=_NOW, scope=scope) == (
            feedback_token.FeedbackClaims(
                digest_id="dig-1", expires_at=datetime(2026, 12, 31, tzinfo=UTC)
            )
        )

        assert auth._is_owner(f"Bearer {token}") is False

        assert (
            feedback_token.verify(TOKEN, TOKEN, now=_NOW, scope=scope)
            is feedback_token.FeedbackTokenError.MALFORMED
        )
