"""The canaries and the search for them (QA6a). A search that cannot find a planted
canary would make every test built on it pass for nothing, so each channel and each
spelling is planted once here and must be found."""

import base64
import logging
import sys
from datetime import UTC
from datetime import datetime
from urllib.parse import quote
from urllib.parse import urlencode

import pytest

from app import redaction
from app import settings
from app.adapters.database import SqliteDatabase
from app.pipeline import feedback_token
from tests.instrumentation import secrets
from tests.instrumentation.secrets import Watch

pytestmark = pytest.mark.requirement("QA6a")

KEY = settings.RESEND_API_KEY


class TestTheCanaries:
    def test_every_setting_that_sounds_like_a_secret_is_listed_as_one(self) -> None:
        """A secret setting added later is watched without anyone remembering to."""

        sounding = {
            name
            for name in vars(settings)
            if name.isupper()
            and any(word in name for word in secrets.SECRET_WORDS)
            and isinstance(getattr(settings, name), str | tuple)
            and name not in secrets.NOT_SECRET
        }

        redacted = {*redaction._WHOLE, *redaction._COOKIES, *redaction._LISTS}

        assert sounding == set(secrets.SECRET_SETTINGS)
        assert redacted == sounding

    @pytest.mark.parametrize("name", secrets.SECRET_SETTINGS)
    def test_every_secret_setting_of_the_test_run_is_a_canary(self, name: str) -> None:
        value = str(getattr(settings, name))

        assert "canary-" in value
        assert len(value) >= settings.MIN_SECRET_LENGTH

    def test_no_canary_is_part_of_another_or_of_any_other_setting(self) -> None:
        found = secrets.canaries()

        others = [
            str(value)
            for name, value in vars(settings).items()
            if name.isupper() and name not in secrets.SECRET_SETTINGS
        ]

        assert len(found) == 18
        assert len(set(found.values())) == len(found)

        for label, value in found.items():
            assert not any(value in other for other in others), label

            assert not any(
                value in second for other, second in found.items() if other != label
            ), label

    def test_each_cookie_of_a_cookie_setting_is_a_canary_of_its_own(self) -> None:
        found = secrets.canaries()

        assert {label for label in found if label.startswith("X_COOKIE")} == {
            "X_COOKIE[0]",
            "X_COOKIE[1]",
        }

        assert all(
            found[label] in settings.X_COOKIE for label in found if "X_C" in label
        )

    def test_a_setting_that_is_switched_off_has_nothing_to_find(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "RESEND_API_KEY", "")

        assert "RESEND_API_KEY" not in secrets.canaries()
        assert secrets.find("") == []


class TestTheSearch:
    @pytest.mark.parametrize(
        "text",
        [
            KEY,
            f"Bearer {KEY}",
            f"https://api.example/v1?key={KEY}&x=1",
            f'{{"authorization": "Bearer {KEY}"}}',
            f"prefix{KEY}suffix",
            KEY.encode().hex(),
            KEY.encode().hex().upper(),
            base64.b64encode(KEY.encode()).decode(),
            base64.b64encode(f"api:{KEY}".encode()).decode(),
            base64.b64encode(f"x{KEY}yz".encode()).decode(),
            base64.b64encode(f"xy{KEY}z".encode()).decode(),
            base64.urlsafe_b64encode(f"user:{KEY}:more".encode()).decode().rstrip("="),
        ],
    )
    def test_a_canary_is_found_as_it_is_inside_a_string_and_encoded(
        self, text: str
    ) -> None:
        assert secrets.find(text) == ["RESEND_API_KEY"]

    def test_a_cookie_is_found_percent_encoded_and_escaped(self) -> None:
        cookie = settings.X_COOKIE

        assert "; " in cookie
        assert secrets.find(quote(cookie, safe="")) == ["X_COOKIE[0]", "X_COOKIE[1]"]

        assert secrets.find(urlencode({"cookie": cookie})) == [
            "X_COOKIE[0]",
            "X_COOKIE[1]",
        ]

        assert secrets.find(cookie.split("; ")[1]) == ["X_COOKIE[1]"]

    def test_a_value_with_characters_that_get_escaped_is_found_in_each_escape(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        value = 'p@ss/word+"quoted"&<1>'
        monkeypatch.setattr(settings, "OWNER_TOKEN", value)

        for spelled in (
            "p%40ss%2Fword%2B%22quoted%22%26%3C1%3E",
            "p@ss/word+&quot;quoted&quot;&amp;&lt;1&gt;",
            'p@ss/word+\\"quoted\\"&<1>',
            "p%40ss/word+%22quoted%22&<1>",
        ):
            assert secrets.find(f"x {spelled} y") == ["OWNER_TOKEN"], spelled

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "canary",
            "canary-resend",
            KEY[:-1],
            KEY[1:],
            KEY.upper(),
            "re_live_0123456789abcdef",
            base64.b64encode(KEY[:-4].encode()).decode(),
        ],
    )
    def test_a_text_without_a_whole_canary_is_clean(self, text: str) -> None:
        assert secrets.find(text) == []

    def test_a_signed_link_token_is_not_the_signing_secret(self) -> None:
        token = feedback_token.sign(
            settings.FEEDBACK_SECRET,
            digest_id="dig-1",
            expires_at=datetime(2027, 1, 1, tzinfo=UTC),
            scope="quiz:depth:more",
        )

        assert secrets.find(token) == []


class TestTheWatch:
    def test_a_canary_in_the_message_the_fields_or_the_traceback_of_a_record_is_found(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The watch reads the line the service's formatter writes, and the formatter
        # takes the secrets out. It is switched off to plant them.
        monkeypatch.setattr(redaction, "_WHOLE", ())
        watch = Watch()

        def record(message: str, **extra: object) -> logging.LogRecord:
            built = logging.LogRecord(
                "app.x", logging.INFO, "f.py", 1, message, (), None
            )

            vars(built).update(extra)

            return built

        try:
            raise RuntimeError(f"header {settings.OWNER_TOKEN} refused")
        except RuntimeError:
            failed = record("Request failed.")
            failed.exc_info = sys.exc_info()

        watch.log_record(record("Clean.", url="https://x.example"))
        watch.log_record(record(f"Key is {KEY}."))
        watch.log_record(record("Fields.", nested={"headers": [f"Bearer {KEY}"]}))
        watch.log_record(failed)

        assert watch.findings == [
            f"RESEND_API_KEY in log (app.x: Key is {KEY}.)",
            "RESEND_API_KEY in log (app.x: Fields.)",
            "OWNER_TOKEN in log (app.x: Request failed.)",
        ]

        assert watch.searched == {"log": 4}

    def test_a_canary_in_any_part_of_an_email_is_found(self) -> None:
        watch = Watch()

        watch.email(subject="s", html="<p>h</p>", text="t", headers="x: y")
        watch.email(subject=KEY, html="<p>h</p>", text="t")
        watch.email(subject="s", html=f"<a href='?k={KEY}'>h</a>", text="t")
        watch.email(subject="s", html="<p>h</p>", text=f"t {KEY}")
        watch.email(subject="s", html="h", text="t", headers=f"authorization: {KEY}")

        assert watch.findings == [
            "RESEND_API_KEY in email (subject)",
            "RESEND_API_KEY in email (html part)",
            "RESEND_API_KEY in email (text part)",
            "RESEND_API_KEY in email (headers)",
        ]

    def test_a_canary_in_the_body_or_a_header_of_a_response_is_found(self) -> None:
        watch = Watch()

        watch.response(request="GET /a", status=200, headers={}, body="ok", sent="")
        watch.response(request="GET /b", status=500, headers={}, body=KEY, sent="")

        watch.response(
            request="GET /c",
            status=302,
            headers={"location": f"/?t={KEY}"},
            body="",
            sent="",
        )

        assert watch.findings == [
            "RESEND_API_KEY in response (GET /b -> 500)",
            "RESEND_API_KEY in response (GET /c -> 302)",
        ]

    def test_a_response_may_repeat_what_its_own_request_carried_and_nothing_else(
        self,
    ) -> None:
        watch = Watch()
        page = f"<input value='{settings.OWNER_TOKEN}'>"

        watch.response(
            request="GET /feedback",
            status=200,
            headers={},
            body=page,
            sent=f"/feedback?token={settings.OWNER_TOKEN}",
        )

        watch.response(
            request="GET /feedback",
            status=200,
            headers={},
            body=page + settings.FEEDBACK_SECRET,
            sent=f"/feedback?token={settings.OWNER_TOKEN}",
        )

        assert watch.findings == ["FEEDBACK_SECRET in response (GET /feedback -> 200)"]

    async def test_a_canary_in_any_column_of_any_table_is_found(self) -> None:
        database = SqliteDatabase(":memory:")
        await database.execute("CREATE TABLE clean (id INTEGER, body TEXT)")
        await database.execute("CREATE TABLE notes (id INTEGER, body TEXT, raw BLOB)")
        await database.execute("INSERT INTO clean VALUES (1, 'nothing')")

        await database.execute(
            "INSERT INTO notes VALUES (1, ?, ?)", (f"error: {KEY}", b"bytes")
        )

        await database.execute(
            "INSERT INTO notes VALUES (2, 'text', ?)", (settings.OWNER_TOKEN.encode(),)
        )

        watch = Watch()

        await watch.database(database)
        await database.close()

        assert watch.findings == [
            "RESEND_API_KEY in database (table notes)",
            "OWNER_TOKEN in database (table notes)",
        ]

        assert watch.searched == {"database": 3}

    def test_printed_lines_are_searched(self) -> None:
        watch = Watch()

        watch.printed("aid runs list", ["2026-11-02 crashed", f"detail {KEY}"])

        assert watch.findings == ["RESEND_API_KEY in output (aid runs list)"]
