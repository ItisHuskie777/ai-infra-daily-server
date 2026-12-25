"""Boundary values on secret length and a partition of public base URLs, for the
two start-up checks of the API.

Both checks are pure functions of the settings, so the tests set the settings and
read the answer.
"""

import pytest

from app import settings
from app.api import app as api_app


class TestWeakSecrets:
    @pytest.mark.parametrize(
        ("length", "weak"),
        [(0, False), (1, True), (19, True), (20, False), (21, False)],
    )
    def test_a_secret_is_weak_when_it_is_set_and_under_20_characters(
        self, monkeypatch: pytest.MonkeyPatch, length: int, weak: bool
    ) -> None:
        monkeypatch.setattr(settings, "OWNER_TOKEN", "t" * length)
        monkeypatch.setattr(settings, "FEEDBACK_SECRET", "s" * 40)

        assert api_app._weak_secrets() == (["OWNER_TOKEN"] if weak else [])

    def test_each_weak_secret_is_named(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "OWNER_TOKEN", "short")
        monkeypatch.setattr(settings, "FEEDBACK_SECRET", "tiny")

        assert api_app._weak_secrets() == ["OWNER_TOKEN", "FEEDBACK_SECRET"]

    def test_a_weak_feedback_secret_alone_is_named(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "FEEDBACK_SECRET", "s" * 19)

        assert api_app._weak_secrets() == ["FEEDBACK_SECRET"]

    def test_the_test_settings_are_not_weak(self) -> None:
        assert settings.MIN_SECRET_LENGTH == 20
        assert api_app._weak_secrets() == []

    def test_serve_exits_before_starting_when_a_secret_is_weak(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        started: list[object] = []
        monkeypatch.setattr(settings, "OWNER_TOKEN", "short")
        monkeypatch.setattr(api_app.uvicorn, "run", lambda *a, **k: started.append(a))

        with pytest.raises(SystemExit) as stopped:
            api_app.serve(host="127.0.0.1", port=8000)

        assert stopped.value.code == 1
        assert started == []

    def test_serve_starts_without_access_log_or_server_header(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        started: list[tuple[tuple[object, ...], dict[str, object]]] = []

        monkeypatch.setattr(
            api_app.uvicorn, "run", lambda *a, **k: started.append((a, k))
        )

        api_app.serve(host="127.0.0.1", port=8123)

        assert started == [
            (
                ("app.api.app:create_app",),
                {
                    "factory": True,
                    "host": "127.0.0.1",
                    "port": 8123,
                    "log_config": None,
                    "access_log": False,
                    "server_header": False,
                },
            )
        ]


class TestPlainHttpOnANetwork:
    @pytest.mark.parametrize(
        ("url", "exposed"),
        [
            ("http://localhost:8000", False),
            ("http://127.0.0.1:8000", False),
            ("http://[::1]:8000", False),
            ("https://digest.example.org", False),
            ("https://192.168.1.5", False),
            ("http://digest.example.org", True),
            ("http://192.168.1.5:8000", True),
            ("http://localhost.example.org", True),
        ],
    )
    def test_only_plain_http_to_another_host_is_exposed(
        self, monkeypatch: pytest.MonkeyPatch, url: str, exposed: bool
    ) -> None:
        monkeypatch.setattr(settings, "PUBLIC_BASE_URL", url)

        assert api_app._is_plain_http_on_a_network() is exposed

    def test_serve_warns_and_still_starts_on_an_exposed_url(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        started: list[object] = []
        monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "http://digest.example.org")
        monkeypatch.setattr(api_app.uvicorn, "run", lambda *a, **k: started.append(a))

        with caplog.at_level("WARNING"):
            api_app.serve(host="0.0.0.0", port=8000)

        assert len(started) == 1
        assert any("plain HTTP" in message for message in caplog.messages)


class TestCreateApp:
    def test_the_documentation_pages_are_off(self) -> None:
        app = api_app.create_app()

        assert app.docs_url is None
        assert app.redoc_url is None
        assert app.openapi_url is None
