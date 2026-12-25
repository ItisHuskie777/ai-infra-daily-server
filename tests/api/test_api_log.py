"""The records the API leaves about what the owner asked for: a manual run from
start to end, each change to a source or to the preferences, and each link from the
email that was refused.

A run started through the API goes on after the response, so the response cannot
say how it ended. The log can, and the operator reads it there. These records are
part of the interface (`tests/contracts/log_records.py`)."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app import settings
from app.api.app import create_app
from app.pipeline import preview
from app.sources import registry
from tests.api.conftest import gated
from tests.api.test_link_routes import quiz_links
from tests.api.test_link_routes import send_digest
from tests.fakes.api import OWNER_HEADERS
from tests.fakes.api import api_client
from tests.fakes.database import InjectedFault
from tests.fakes.world import World
from tests.fakes.world import build_world
from tests.instrumentation import logs

_FINISHED = "Manual run finished."
_CRASHED = "Manual run crashed."
_CANCELLED = "Manual run cancelled."


@pytest.fixture(autouse=True)
def capture_from_info(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="app")


@pytest.fixture
async def served(world: World) -> AsyncGenerator[tuple[FastAPI, httpx.AsyncClient]]:
    """The application with its client, for the tests that wait for the run task."""

    app = create_app(context_factory=lambda: world.ctx)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        yield app, client


async def _run_to_the_end(
    served: tuple[FastAPI, httpx.AsyncClient], **body: bool
) -> None:
    """Starts a run and waits for its task and for the callback that logs the end."""

    app, client = served
    response = await client.post("/api/runs", headers=OWNER_HEADERS, json=body)
    assert response.status_code == 202
    await asyncio.wait([app.state.run_task], timeout=5)
    await asyncio.sleep(0)


@pytest.mark.requirement("FR7.1")
class TestManualRun:
    async def test_an_accepted_run_is_logged_with_the_id_the_response_gives(
        self, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        response = await client.post(
            "/api/runs", headers=OWNER_HEADERS, json={"force": True}
        )

        assert response.json() == {"run_id": "id-0001"}

        assert logs.interface_record(caplog, "Manual run started.") == {
            "run_id": "id-0001"
        }

    async def test_a_run_that_ends_says_why_it_ended_and_names_no_digest(
        self,
        served: tuple[FastAPI, httpx.AsyncClient],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        await _run_to_the_end(served, force=True)

        assert logs.interface_record(caplog, "Manual run finished.") == {
            "digest_id": None,
            "reason": "nothing new to send",
        }

    async def test_a_run_that_raises_is_an_error_with_the_task_and_the_exception(
        self,
        world: World,
        served: tuple[FastAPI, httpx.AsyncClient],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        world.database.fail_at(5)

        await _run_to_the_end(served, force=True)

        assert logs.interface_record(caplog, "Manual run crashed.") == {
            "task": "run-id-0001",
            "error": repr(InjectedFault("write 5 failed")),
        }

        assert logs.interface_records(caplog, "Manual run finished.") == []

    async def test_a_run_cancelled_by_shutdown_is_a_warning_with_the_task(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        world = await build_world(database_path=str(tmp_path / "service.sqlite"))
        gate = gated(world)
        gate.hold = True

        async with api_client(world) as client:
            await client.post("/api/runs", headers=OWNER_HEADERS, json={"force": True})
            await asyncio.wait_for(gate.started.wait(), timeout=5)

        await asyncio.sleep(0)
        await world.close()

        assert logs.interface_record(caplog, "Manual run cancelled.") == {
            "task": "run-id-0001"
        }

        assert logs.interface_records(caplog, "Manual run finished.") == []


class TestTheEndOfAManualRunCarriesItsId:
    """`docs/deployment.md` says every line of a run carries its `run_id`. The lines
    are read as the formatter writes them, which is where the id is added."""

    async def test_a_run_that_ends(
        self, served: tuple[FastAPI, httpx.AsyncClient]
    ) -> None:
        with logs.json_lines() as lines:
            await _run_to_the_end(served, force=True)

        (finished,) = [line for line in lines if line["message"] == _FINISHED]
        assert finished.get("run_id") == "id-0001"

    async def test_a_run_that_raises(
        self, world: World, served: tuple[FastAPI, httpx.AsyncClient]
    ) -> None:
        world.database.fail_at(5)

        with logs.json_lines() as lines:
            await _run_to_the_end(served, force=True)

        (crashed,) = [line for line in lines if line["message"] == _CRASHED]
        assert crashed.get("run_id") == "id-0001"

    async def test_a_run_cancelled_by_shutdown(self, tmp_path: Path) -> None:
        world = await build_world(database_path=str(tmp_path / "service.sqlite"))
        gate = gated(world)
        gate.hold = True

        with logs.json_lines() as lines:
            async with api_client(world) as client:
                await client.post(
                    "/api/runs", headers=OWNER_HEADERS, json={"force": True}
                )

                await asyncio.wait_for(gate.started.wait(), timeout=5)

            await asyncio.sleep(0)

        await world.close()

        (cancelled,) = [line for line in lines if line["message"] == _CANCELLED]
        assert cancelled.get("run_id") == "id-0001"


class TestOwnerChanges:
    async def test_a_patched_source_is_named(
        self, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        response = await client.patch(
            "/api/sources/beta", headers=OWNER_HEADERS, json={"weight": 1.5}
        )

        assert response.status_code == 200
        assert logs.interface_record(caplog, "Source patched.") == {"source_id": "beta"}

    async def test_a_patch_that_is_refused_is_not_logged_as_a_change(
        self, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        response = await client.patch(
            "/api/sources/unknown", headers=OWNER_HEADERS, json={"weight": 1.5}
        )

        assert response.status_code == 404
        assert logs.interface_records(caplog, "Source patched.") == []

    async def test_stored_preferences_are_logged_without_their_content(
        self, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        response = await client.put(
            "/api/preferences",
            headers=OWNER_HEADERS,
            json={
                "profile": {
                    "email": "new@example.org",
                    "timezone": "Asia/Shanghai",
                    "delivery_hour": 7,
                    "digest_style": "deep",
                }
            },
        )

        assert response.status_code == 200
        assert logs.interface_record(caplog, "Preferences updated.") == {}
        assert "new@example.org" not in caplog.text

    async def test_preferences_that_are_refused_are_not_logged_as_stored(
        self, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        response = await client.put("/api/preferences", headers=OWNER_HEADERS, json={})

        assert response.status_code == 400
        assert logs.interface_records(caplog, "Preferences updated.") == []


async def test_a_dry_run_through_the_api_says_where_the_preview_is(
    world: World,
    served: tuple[FastAPI, httpx.AsyncClient],
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(preview, "_DIRECTORY", tmp_path)
    # The route reads the adapter registry; the world's adapter has the items.
    monkeypatch.setitem(registry.ADAPTERS, "rss", world.adapter)
    world.new_items("alpha", 2)

    await _run_to_the_end(served, force=True, dry_run=True)

    path = tmp_path / "digest-2026-11-02.html"

    assert logs.interface_record(caplog, "Dry run preview written.") == {
        "path": str(path)
    }

    assert "A scripted headline" in path.read_text(encoding="utf-8")


@pytest.mark.requirement("FR7.2")
class TestRefusedLinks:
    """The page a refused link shows says little on purpose. The reason has to be
    somewhere the operator can read it, without the token."""

    async def test_a_feedback_link_with_a_changed_token_is_a_warning_with_the_reason(
        self, world: World, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        sent = await send_digest(world)
        form = sent.feedback_form(world, "mute_source", signed_as="more_like_this")

        response = await client.post("/feedback", data=form)

        assert response.status_code == 400

        assert logs.interface_record(caplog, "Email link refused.") == {
            "link": "feedback",
            "reason": "invalid",
        }

        assert form["token"] not in caplog.text

    async def test_a_feedback_link_used_twice_is_logged_the_second_time(
        self, world: World, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        sent = await send_digest(world)
        form = sent.feedback_form(world, "more_like_this")

        await client.post("/feedback", data=form)
        refused_after_one = logs.interface_records(caplog, "Email link refused.")
        await client.post("/feedback", data=form)

        assert refused_after_one == []

        assert logs.interface_record(caplog, "Email link refused.") == {
            "link": "feedback",
            "reason": "already_applied",
        }

    async def test_a_quiz_link_past_its_expiry_is_a_warning_with_the_reason(
        self, world: World, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        await send_digest(world)
        link = quiz_links(world)[0]
        world.clock.advance(timedelta(days=settings.FEEDBACK_TOKEN_DAYS, seconds=1))

        response = await client.post("/quiz", data=link)

        assert response.status_code == 400

        assert logs.interface_record(caplog, "Email link refused.") == {
            "link": "quiz",
            "reason": "expired",
        }

    async def test_a_link_to_a_digest_that_is_gone_is_a_warning_with_the_reason(
        self, world: World, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        sent = await send_digest(world)
        sent.digest_id = "no-such-digest"

        response = await client.post(
            "/feedback", data=sent.feedback_form(world, "more_like_this")
        )

        assert response.status_code == 400

        assert logs.interface_record(caplog, "Email link refused.") == {
            "link": "feedback",
            "reason": "unknown_target",
        }
