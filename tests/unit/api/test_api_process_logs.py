"""The log records of the API process that are part of the interface
(`tests/contracts/log_records.py`): the two start-up checks of `aid serve`, the
migration at start, the shutdown during a manual run, and the refusal of an owner
request.

Three of the five say why the process did not start or what it stopped, and the
process itself can only exit with 1. The refusal is the record
`docs/deployment.md` tells the operator to look for. Each test pins the level, the
message and the values of the fields.
"""

import asyncio
from pathlib import Path

import pytest
from fastapi import HTTPException

from app import settings
from app.api import app as api_app
from app.api import auth
from app.pipeline.run import RunOutcome
from tests.fakes.world import World
from tests.instrumentation import logs


class TestServe:
    def test_a_short_secret_is_an_error_that_names_the_setting_and_the_minimum(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        started: list[object] = []
        monkeypatch.setattr(settings, "OWNER_TOKEN", "short-owner-token")
        monkeypatch.setattr(settings, "FEEDBACK_SECRET", "short-secret")
        monkeypatch.setattr(api_app.uvicorn, "run", lambda *a, **k: started.append(a))

        with pytest.raises(SystemExit) as stopped:
            api_app.serve(host="127.0.0.1", port=8000)

        assert stopped.value.code == 1
        assert started == []

        assert logs.interface_record(
            caplog, "API not started: a secret is too short."
        ) == {"names": ["OWNER_TOKEN", "FEEDBACK_SECRET"], "minimum_length": 20}

        assert "short-owner-token" not in caplog.text
        assert "short-secret" not in caplog.text

    def test_plain_http_on_a_network_address_is_a_warning_and_the_api_starts(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        started: list[object] = []
        monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "http://digest.example.org")
        monkeypatch.setattr(api_app.uvicorn, "run", lambda *a, **k: started.append(a))

        api_app.serve(host="0.0.0.0", port=8000)

        assert len(started) == 1

        assert (
            logs.interface_record(
                caplog,
                "PUBLIC_BASE_URL is plain HTTP on a network address: the link tokens "
                "and the owner token would cross the network unencrypted.",
            )
            == {}
        )


class TestLifespan:
    async def test_a_migration_that_fails_at_start_is_an_error_and_exit_1(
        self,
        world: World,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        (tmp_path / "9999_bad.sql").write_text(
            "INSERT INTO missing VALUES (1);", encoding="utf-8"
        )

        monkeypatch.setattr(settings, "MIGRATIONS_DIRECTORY", tmp_path)
        app = api_app.create_app(context_factory=lambda: world.ctx)

        with pytest.raises(SystemExit) as stopped:
            async with app.router.lifespan_context(app):
                pytest.fail("the API started")

        assert stopped.value.code == 1

        assert (
            logs.interface_record(caplog, "API stopped: database migration failed.")
            == {}
        )

    async def test_a_shutdown_during_a_manual_run_is_a_warning_and_cancels_the_run(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        app = api_app.create_app(context_factory=lambda: world.ctx)

        async def never_ends() -> RunOutcome:
            await asyncio.Event().wait()

            raise AssertionError("the run was not cancelled")

        async with app.router.lifespan_context(app):
            app.state.run_task = asyncio.create_task(never_ends())
            await asyncio.sleep(0)

        assert app.state.run_task.cancelled()

        assert (
            logs.interface_record(caplog, "Cancelling the in-flight run for shutdown.")
            == {}
        )

    async def test_a_shutdown_after_the_run_ended_logs_no_cancellation(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        app = api_app.create_app(context_factory=lambda: world.ctx)

        async def ends() -> None:
            return None

        async with app.router.lifespan_context(app):
            app.state.run_task = asyncio.create_task(ends())
            await app.state.run_task

        assert (
            logs.interface_records(caplog, "Cancelling the in-flight run for shutdown.")
            == []
        )


@pytest.mark.requirement("S3")
class TestOwnerCheck:
    @pytest.mark.parametrize("header", ["", "Bearer secret-guess"])
    async def test_a_refused_owner_request_is_a_warning_without_the_header(
        self, caplog: pytest.LogCaptureFixture, header: str
    ) -> None:
        with pytest.raises(HTTPException):
            await auth.require_owner(header)

        assert logs.interface_record(caplog, "Owner API request refused.") == {}
        assert "secret-guess" not in caplog.text

    async def test_a_request_with_any_token_is_refused_and_logged_when_the_api_is_off(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(settings, "OWNER_TOKEN", "")

        with pytest.raises(HTTPException):
            await auth.require_owner("Bearer ")

        assert logs.interface_record(caplog, "Owner API request refused.") == {}
