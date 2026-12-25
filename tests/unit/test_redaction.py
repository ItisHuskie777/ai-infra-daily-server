"""Example tests for taking the secrets out of a text (QA6a)."""

import pytest

from app import redaction
from app import settings

pytestmark = pytest.mark.requirement("QA6a")


class TestRedact:
    def test_a_text_without_a_secret_is_returned_as_it_is(self) -> None:
        text = "Email provider rejected the message. status=403 key=re_other"

        assert redaction.redact(text) == text
        assert redaction.redact("") == ""

    @pytest.mark.parametrize("name", redaction._WHOLE)
    def test_each_secret_is_replaced_by_the_name_of_its_setting(
        self, name: str
    ) -> None:
        value = getattr(settings, name)

        assert (
            redaction.redact(f"Bearer {value}; {value}.")
            == f"Bearer [{name}]; [{name}]."
        )

    @pytest.mark.parametrize("name", redaction._COOKIES)
    def test_a_cookie_header_and_each_cookie_of_it_are_replaced(
        self, name: str
    ) -> None:
        header = getattr(settings, name)
        first, second = header.split("; ")
        first_name = first.partition("=")[0]
        second_name = second.partition("=")[0]

        assert redaction.redact(f"cookie: {header}") == (
            f"cookie: {first_name}=[{name}]; {second_name}=[{name}]"
        )

        assert redaction.redact(f"bad cookie {second}") == (
            f"bad cookie {second_name}=[{name}]"
        )

    @pytest.mark.parametrize("name", redaction._LISTS)
    def test_each_entry_of_a_list_of_secrets_is_replaced(self, name: str) -> None:
        first, second = getattr(settings, name)

        assert redaction.redact(f"{first} and {second}") == f"[{name}] and [{name}]"

    def test_the_database_address_and_its_password_are_replaced(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        url = "postgresql://aid_app:dummy%2Fword-1@db.example:5432/aid"
        monkeypatch.setattr(settings, "DATABASE_URL", url)

        assert redaction.redact(f"cannot reach {url}") == "cannot reach [DATABASE_URL]"

        assert redaction.redact("bad password dummy%2Fword-1") == (
            "bad password [DATABASE_URL]"
        )

        assert redaction.redact("bad password dummy/word-1") == (
            "bad password [DATABASE_URL]"
        )

    def test_a_short_cookie_value_is_left_since_it_is_a_word_of_other_texts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            settings, "X_COOKIE", "lang=en; flag=1; id=1234567; s=12345678"
        )

        assert redaction.redact("en 1 1234567 12345678") == "en 1 1234567 [X_COOKIE]"

    def test_a_setting_that_is_empty_replaces_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "RESEND_API_KEY", "")
        monkeypatch.setattr(settings, "X_COOKIE", "")

        assert redaction.redact("a b c") == "a b c"

    def test_a_secret_that_contains_another_is_replaced_whole(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "LLM_API_KEY", "shared-secret-0123456789")

        monkeypatch.setattr(
            settings, "REDDIT_CLIENT_SECRET", "shared-secret-0123456789-longer"
        )

        assert redaction.redact("x shared-secret-0123456789-longer y") == (
            "x [REDDIT_CLIENT_SECRET] y"
        )

    def test_a_secret_is_found_inside_a_json_string_that_escaped_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "LLM_API_KEY", 'quote"and\\slash-0123456789')

        assert redaction.redact('{"token": "quote\\"and\\\\slash-0123456789"}') == (
            '{"token": "[LLM_API_KEY]"}'
        )

    def test_an_encoded_secret_is_not_found(self) -> None:
        """The stated limit: the secret is replaced as the settings write it."""

        encoded = settings.LLM_API_KEY.encode().hex()

        assert redaction.redact(encoded) == encoded
