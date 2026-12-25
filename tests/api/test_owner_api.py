"""A partition of the authorisation header applied to every owner route (S3), then
boundary values on the inputs of each route.

The routes are read from the router object, so a route added later is tested without
anyone remembering to add it. The requests go through the whole application stack in
process, with the middleware in place.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.routing import APIRoute

from app import settings
from app.api import routes
from app.models import DeliveryStatus
from app.models import Digest
from app.models import DigestStyle
from app.models import RunStatus
from tests.api.conftest import GatedAdapter
from tests.api.conftest import dump
from tests.api.conftest import gated
from tests.fakes.api import OWNER_HEADERS
from tests.fakes.api import api_client
from tests.fakes.world import World
from tests.fakes.world import build_world

OWNER_ROUTES = [
    (method, route.path.replace("{", "").replace("}", ""))
    for route in routes.owner.routes
    if isinstance(route, APIRoute)
    for method in sorted(route.methods)
]
REFUSED_HEADERS = {
    "no header": {},
    "empty header": {"authorization": ""},
    "token without a scheme": {"authorization": settings.OWNER_TOKEN},
    "basic scheme": {"authorization": f"Basic {settings.OWNER_TOKEN}"},
    "lower-case scheme": {"authorization": f"bearer {settings.OWNER_TOKEN}"},
    "wrong token": {"authorization": "Bearer wrong-token-0123456789"},
    "token with a suffix": {"authorization": f"Bearer {settings.OWNER_TOKEN}x"},
    "token in another header": {"x-owner-token": settings.OWNER_TOKEN},
}
# What each route answers to the owner for an empty body and placeholder ids. Each
# status comes from the route itself, so it shows the request passed the token check:
# a list is served, an empty change is refused, an unknown id is not found, a body
# without its required field fails validation, and a run is accepted.
LET_THROUGH = {
    ("GET", "/api/sources"): 200,
    ("PATCH", "/api/sources/source_id"): 400,
    ("GET", "/api/digests"): 200,
    ("GET", "/api/digests/digest_id"): 404,
    ("GET", "/api/threads"): 200,
    ("PATCH", "/api/threads/thread_id"): 422,
    ("GET", "/api/preferences"): 200,
    ("PUT", "/api/preferences"): 400,
    ("GET", "/api/runs"): 200,
    ("POST", "/api/runs"): 202,
}
SECURITY_HEADERS = (
    "x-content-type-options",
    "x-frame-options",
    "referrer-policy",
    "cache-control",
    "content-security-policy",
)


async def send(
    client: httpx.AsyncClient, method: str, path: str, headers: dict[str, str]
) -> httpx.Response:
    body = None if method == "GET" else {}

    return await client.request(method, path, headers=headers, json=body)


@pytest.mark.requirement("S3")
class TestOwnerAuthentication:
    def test_the_router_has_the_ten_owner_routes(self) -> None:
        assert len(OWNER_ROUTES) == 10
        assert all(path.startswith("/api/") for _, path in OWNER_ROUTES)

        assert len(routes.owner.routes) == len(
            [route for route in routes.owner.routes if isinstance(route, APIRoute)]
        )

    @pytest.mark.parametrize(("method", "path"), OWNER_ROUTES)
    @pytest.mark.parametrize("case", list(REFUSED_HEADERS))
    async def test_a_request_without_the_owner_token_gets_401_and_changes_nothing(
        self,
        world: World,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        case: str,
    ) -> None:
        before = await dump(world)

        response = await send(client, method, path, REFUSED_HEADERS[case])

        assert response.status_code == 401
        assert response.json() == {"detail": "unauthorised"}
        assert await dump(world) == before
        assert world.ids.new() == "id-0001"

    @pytest.mark.parametrize(("method", "path"), OWNER_ROUTES)
    async def test_a_request_with_the_owner_token_is_let_through(
        self, client: httpx.AsyncClient, method: str, path: str
    ) -> None:
        response = await send(client, method, path, OWNER_HEADERS)

        assert response.status_code == LET_THROUGH[method, path]

    @pytest.mark.parametrize(("method", "path"), OWNER_ROUTES)
    async def test_an_empty_owner_token_switches_every_route_off(
        self,
        monkeypatch: pytest.MonkeyPatch,
        client: httpx.AsyncClient,
        method: str,
        path: str,
    ) -> None:
        monkeypatch.setattr(settings, "OWNER_TOKEN", "")

        for headers in (OWNER_HEADERS, {"authorization": "Bearer "}, {}):
            response = await send(client, method, path, headers)

            assert response.status_code == 401

    @pytest.mark.parametrize(
        ("method", "path"),
        [("GET", "/api/health"), ("GET", "/feedback"), ("GET", "/quiz")],
    )
    async def test_the_public_routes_need_no_token(
        self, client: httpx.AsyncClient, method: str, path: str
    ) -> None:
        assert (await client.request(method, path)).status_code == 200


class TestSecurityHeaders:
    @pytest.mark.parametrize(
        ("method", "path", "headers", "status"),
        [
            ("GET", "/api/health", {}, 200),
            ("GET", "/api/sources", {}, 401),
            ("GET", "/api/sources", OWNER_HEADERS, 200),
            ("GET", "/api/digests/none", OWNER_HEADERS, 404),
            ("GET", "/no/such/route", {}, 404),
            ("PATCH", "/api/sources/alpha", OWNER_HEADERS, 422),
            ("DELETE", "/api/sources", OWNER_HEADERS, 405),
            ("GET", "/feedback", {}, 200),
        ],
    )
    async def test_every_response_of_the_application_carries_them(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        headers: dict[str, str],
        status: int,
    ) -> None:
        body = "not json" if method == "PATCH" else None

        response = await client.request(method, path, headers=headers, content=body)

        assert response.status_code == status
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["cache-control"] == "no-store"
        assert "default-src 'none'" in response.headers["content-security-policy"]

    async def test_the_documentation_pages_do_not_exist(
        self, client: httpx.AsyncClient
    ) -> None:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert (await client.get(path, headers=OWNER_HEADERS)).status_code == 404


class TestBodyLimit:
    async def test_a_body_over_the_limit_is_refused_before_authentication(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        response = await client.post(
            "/api/runs", content=b"x" * (settings.MAX_REQUEST_BYTES + 1)
        )

        assert response.status_code == 413
        assert await world.ctx.runs.list_recent(limit=1) == []

    async def test_a_body_of_exactly_the_limit_reaches_authentication(
        self, client: httpx.AsyncClient
    ) -> None:
        response = await client.post(
            "/api/runs", content=b"x" * settings.MAX_REQUEST_BYTES
        )

        assert response.status_code == 401

    async def test_a_chunked_body_is_refused(self, client: httpx.AsyncClient) -> None:
        async def chunks() -> AsyncIterator[bytes]:
            yield b"{}"

        response = await client.post(
            "/api/runs",
            content=chunks(),
            headers=OWNER_HEADERS,
        )

        assert response.status_code == 411

    async def test_a_refusal_for_size_carries_the_security_headers(
        self, client: httpx.AsyncClient
    ) -> None:
        response = await client.post(
            "/api/runs", content=b"x" * (settings.MAX_REQUEST_BYTES + 1)
        )

        assert response.status_code == 413
        assert all(name in response.headers for name in SECURITY_HEADERS)


class TestSources:
    async def test_the_list_holds_every_source_in_id_order(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        body = (await client.get("/api/sources", headers=OWNER_HEADERS)).json()

        stored = await world.ctx.sources.list_all()
        assert [source["id"] for source in body["sources"]] == [s.id for s in stored]
        alpha = next(s for s in body["sources"] if s["id"] == "alpha")

        assert alpha == {
            "id": "alpha",
            "name": "Source alpha",
            "category": "media",
            "language": "en",
            "enabled": True,
            "weight": 1.0,
            "config": {"kind": "rss", "url": "https://alpha.example.org/feed"},
        }

    @pytest.mark.requirement("FR1.4")
    @pytest.mark.parametrize("weight", [0.2, 0.2001, 1.0, 1.9999, 2.0])
    async def test_a_weight_inside_the_range_is_stored(
        self, world: World, client: httpx.AsyncClient, weight: float
    ) -> None:
        response = await client.patch(
            "/api/sources/alpha", headers=OWNER_HEADERS, json={"weight": weight}
        )

        assert response.status_code == 200
        assert response.json()["source"]["weight"] == weight
        assert response.json()["source"]["enabled"] is True
        stored = await world.ctx.sources.find_by_id("alpha")
        assert stored.weight == weight

    @pytest.mark.requirement("FR1.4")
    @pytest.mark.parametrize("weight", [0.19, 0.1999, 2.01, 2.0001, 0, -1, 1e9])
    async def test_a_weight_outside_the_range_is_refused(
        self, world: World, client: httpx.AsyncClient, weight: float
    ) -> None:
        before = await dump(world)

        response = await client.patch(
            "/api/sources/alpha",
            headers=OWNER_HEADERS,
            json={"weight": weight, "enabled": False},
        )

        assert response.status_code == 422
        assert await dump(world) == before

    @pytest.mark.parametrize(
        "patch",
        [{"weight": "heavy"}, {"weight": None, "enabled": "maybe"}, {"extra": 1}, []],
    )
    async def test_a_malformed_patch_is_refused(
        self, world: World, client: httpx.AsyncClient, patch: object
    ) -> None:
        before = await dump(world)

        response = await client.patch(
            "/api/sources/alpha", headers=OWNER_HEADERS, json=patch
        )

        assert response.status_code == 422
        assert await dump(world) == before

    @pytest.mark.parametrize("patch", [{}, {"weight": None}, {"enabled": None}])
    async def test_a_patch_with_nothing_to_change_is_refused(
        self, client: httpx.AsyncClient, patch: dict[str, object]
    ) -> None:
        response = await client.patch(
            "/api/sources/alpha", headers=OWNER_HEADERS, json=patch
        )

        assert response.status_code == 400
        assert response.json() == {"error": "enabled or weight is required"}

    @pytest.mark.parametrize(
        "patch", [{"enabled": False}, {"weight": 1.5}, {"enabled": True, "weight": 1}]
    )
    async def test_an_unknown_source_is_404(
        self, world: World, client: httpx.AsyncClient, patch: dict[str, object]
    ) -> None:
        before = await dump(world)

        response = await client.patch(
            "/api/sources/nope", headers=OWNER_HEADERS, json=patch
        )

        assert response.status_code == 404
        assert response.json() == {"error": "not_found"}
        assert await dump(world) == before

    async def test_a_source_is_switched_off_and_on(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        off = await client.patch(
            "/api/sources/alpha", headers=OWNER_HEADERS, json={"enabled": False}
        )

        enabled_after_off = {s.id for s in await world.ctx.sources.list_enabled()}

        on = await client.patch(
            "/api/sources/alpha", headers=OWNER_HEADERS, json={"enabled": True}
        )

        enabled_after_on = {s.id for s in await world.ctx.sources.list_enabled()}

        assert off.json()["source"]["enabled"] is False
        assert off.json()["source"]["weight"] == 1.0
        assert enabled_after_off == {"beta", "gamma"}
        assert on.json()["source"]["enabled"] is True
        assert enabled_after_on == {"alpha", "beta", "gamma"}

    async def test_both_fields_change_in_one_patch_and_only_that_source(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        world.clock.advance(timedelta(minutes=5))

        response = await client.patch(
            "/api/sources/beta",
            headers=OWNER_HEADERS,
            json={"enabled": False, "weight": 0.5},
        )

        assert response.json()["source"]["enabled"] is False
        assert response.json()["source"]["weight"] == 0.5

        rows = await world.database.fetch_all(
            "SELECT id, enabled, weight, updated_at FROM sources "
            "WHERE id IN ('alpha', 'beta') ORDER BY id"
        )

        assert rows == [
            {
                "id": "alpha",
                "enabled": 1,
                "weight": 1.0,
                "updated_at": "2026-11-02T09:00:00.000000Z",
            },
            {
                "id": "beta",
                "enabled": 0,
                "weight": 0.5,
                "updated_at": "2026-11-02T09:05:00.000000Z",
            },
        ]


def stored_digest(number: int, world: World) -> Digest:
    return Digest(
        id=f"digest-{number:03d}",
        date=f"2026-{1 + number // 28:02d}-{1 + number % 28:02d}",
        style=DigestStyle.BALANCED,
        subject=f"Subject {number}",
        html=f"<p>Digest {number} <script>x</script></p>",
        health=(),
        delivery_status=DeliveryStatus.SENT,
        delivery_error=None,
        created_at=world.clock.now() + timedelta(minutes=number),
    )


class TestDigests:
    async def test_an_empty_database_lists_nothing(
        self, client: httpx.AsyncClient
    ) -> None:
        response = await client.get("/api/digests", headers=OWNER_HEADERS)

        assert response.json() == {"digests": []}

    async def test_a_digest_is_listed_without_its_html(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        world.new_items("alpha", 2)
        world.email.fail_next()
        outcome = await world.run()

        body = (await client.get("/api/digests", headers=OWNER_HEADERS)).json()

        (digest,) = body["digests"]

        assert digest == {
            "id": outcome.digest_id,
            "date": "2026-11-02",
            "style": "balanced",
            "subject": world.email.attempts[0].subject,
            "delivery_status": "failed",
            "delivery_error": "network",
            "created_at": "2026-11-02T09:00:00+00:00",
        }

    @pytest.mark.parametrize(
        ("limit", "expected"),
        [
            (None, 10),
            (-5, 1),
            (0, 1),
            (1, 1),
            (2, 2),
            (50, 50),
            (51, 50),
            (1000, 50),
        ],
    )
    async def test_the_limit_is_held_between_1_and_50(
        self,
        world: World,
        client: httpx.AsyncClient,
        limit: int | None,
        expected: int,
    ) -> None:
        for number in range(52):
            await world.ctx.digests.save(stored_digest(number, world), [])

        response = await client.get(
            "/api/digests",
            headers=OWNER_HEADERS,
            params={} if limit is None else {"limit": limit},
        )

        ids = [digest["id"] for digest in response.json()["digests"]]
        assert ids == [f"digest-{51 - index:03d}" for index in range(expected)]

    async def test_a_limit_that_is_not_a_number_is_refused(
        self, client: httpx.AsyncClient
    ) -> None:
        response = await client.get(
            "/api/digests", headers=OWNER_HEADERS, params={"limit": "many"}
        )

        assert response.status_code == 422

    async def test_a_stored_digest_is_served_as_its_html(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        await world.ctx.digests.save(stored_digest(7, world), [])

        response = await client.get("/api/digests/digest-007", headers=OWNER_HEADERS)

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert response.text == "<p>Digest 7 <script>x</script></p>"
        assert "default-src 'none'" in response.headers["content-security-policy"]

    async def test_an_unknown_digest_is_404(self, client: httpx.AsyncClient) -> None:
        response = await client.get("/api/digests/none", headers=OWNER_HEADERS)

        assert response.status_code == 404
        assert response.json() == {"error": "not_found"}


class TestThreads:
    async def thread_id(self, world: World) -> str:
        world.new_items("alpha", 1)
        await world.run()
        (row,) = await world.database.fetch_all("SELECT id FROM threads")

        return str(row["id"])

    @pytest.mark.requirement("FR4.2")
    async def test_a_thread_is_pinned_with_its_keywords_and_unpinned(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        thread_id = await self.thread_id(world)

        pinned = await client.patch(
            f"/api/threads/{thread_id}", headers=OWNER_HEADERS, json={"pinned": True}
        )

        stored_pinned = await world.ctx.threads.find_by_id(thread_id)

        unpinned = await client.patch(
            f"/api/threads/{thread_id}", headers=OWNER_HEADERS, json={"pinned": False}
        )

        stored_unpinned = await world.ctx.threads.find_by_id(thread_id)

        assert pinned.status_code == 200
        assert pinned.json()["thread"]["id"] == thread_id
        assert pinned.json()["thread"]["pinned"] is True
        assert pinned.json()["thread"]["pinned_query"] not in {None, ""}
        assert stored_pinned.pinned is True
        assert stored_pinned.pinned_query == pinned.json()["thread"]["pinned_query"]
        assert unpinned.json()["thread"]["pinned"] is False
        assert unpinned.json()["thread"]["pinned_query"] is None
        assert stored_unpinned.pinned is False
        assert stored_unpinned.pinned_query is None

    async def test_an_unknown_thread_is_404(self, client: httpx.AsyncClient) -> None:
        response = await client.patch(
            "/api/threads/thr-none", headers=OWNER_HEADERS, json={"pinned": True}
        )

        assert response.status_code == 404
        assert response.json() == {"error": "not_found"}

    @pytest.mark.parametrize("patch", [{}, {"pinned": None}, {"pinned": "x"}])
    async def test_a_patch_without_a_boolean_is_refused(
        self, world: World, client: httpx.AsyncClient, patch: dict[str, object]
    ) -> None:
        thread_id = await self.thread_id(world)

        response = await client.patch(
            f"/api/threads/{thread_id}", headers=OWNER_HEADERS, json=patch
        )

        assert response.status_code == 422

    async def test_the_pinned_filter_lists_only_pinned_threads(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        world.new_items("alpha", 2)
        await world.run()
        rows = await world.database.fetch_all("SELECT id FROM threads ORDER BY id")
        first, second = (str(row["id"]) for row in rows)

        await client.patch(
            f"/api/threads/{first}", headers=OWNER_HEADERS, json={"pinned": True}
        )

        every = (await client.get("/api/threads", headers=OWNER_HEADERS)).json()

        pinned = (
            await client.get("/api/threads?pinned=true", headers=OWNER_HEADERS)
        ).json()

        unfiltered = (
            await client.get("/api/threads?pinned=false", headers=OWNER_HEADERS)
        ).json()

        assert {thread["id"] for thread in every["threads"]} == {first, second}
        assert [thread["id"] for thread in pinned["threads"]] == [first]
        assert unfiltered == every

    @pytest.mark.requirement("FR4.2")
    @pytest.mark.parametrize(
        ("idle", "listed"),
        [(timedelta(days=7), True), (timedelta(days=7, seconds=1), False)],
    )
    async def test_a_thread_drops_off_the_list_after_seven_idle_days(
        self,
        world: World,
        client: httpx.AsyncClient,
        idle: timedelta,
        listed: bool,
    ) -> None:
        thread_id = await self.thread_id(world)

        await client.patch(
            f"/api/threads/{thread_id}", headers=OWNER_HEADERS, json={"pinned": True}
        )

        world.clock.advance(idle)

        for path in ("/api/threads", "/api/threads?pinned=true"):
            body = (await client.get(path, headers=OWNER_HEADERS)).json()

            assert [thread["id"] for thread in body["threads"]] == (
                [thread_id] if listed else []
            )


PROFILE = {
    "email": "owner@example.org",
    "timezone": "Europe/London",
    "delivery_hour": 8,
    "digest_style": "balanced",
}


class TestPreferences:
    async def test_the_defaults_come_from_the_settings(
        self, client: httpx.AsyncClient
    ) -> None:
        body = (await client.get("/api/preferences", headers=OWNER_HEADERS)).json()

        assert body["profile"] == PROFILE

        assert body["interests"] == {
            "topics": [],
            "keywords_include": [],
            "keywords_exclude": [],
            "followed_authors": [],
            "preferred_sources": [],
            "blocked_sources": [],
            "technical_depth": "practical",
            "topic_weights": {},
        }

    @pytest.mark.parametrize("payload", [{}, {"profile": None, "interests": None}])
    async def test_an_empty_payload_is_refused(
        self, client: httpx.AsyncClient, payload: dict[str, object]
    ) -> None:
        response = await client.put(
            "/api/preferences", headers=OWNER_HEADERS, json=payload
        )

        assert response.status_code == 400
        assert response.json() == {"error": "profile or interests is required"}

    @pytest.mark.requirement("FR7.1")
    @pytest.mark.parametrize("hour", [0, 23])
    async def test_the_first_and_last_delivery_hour_are_stored(
        self, world: World, client: httpx.AsyncClient, hour: int
    ) -> None:
        response = await client.put(
            "/api/preferences",
            headers=OWNER_HEADERS,
            json={"profile": {**PROFILE, "delivery_hour": hour}},
        )

        assert response.status_code == 200
        assert response.json()["profile"]["delivery_hour"] == hour
        assert (await world.ctx.preferences.profile()).delivery_hour == hour

    @pytest.mark.requirement("FR7.1")
    @pytest.mark.parametrize("hour", [-1, 24, 8.5, "eight", None])
    async def test_a_delivery_hour_outside_the_day_is_refused(
        self, world: World, client: httpx.AsyncClient, hour: object
    ) -> None:
        before = await dump(world)

        response = await client.put(
            "/api/preferences",
            headers=OWNER_HEADERS,
            json={"profile": {**PROFILE, "delivery_hour": hour}},
        )

        assert response.status_code == 422
        assert await dump(world) == before

    @pytest.mark.parametrize("zone", ["Mars/Olympus", "", "europe/london", "GMT+25"])
    async def test_an_unknown_timezone_is_refused_and_nothing_is_stored(
        self, world: World, client: httpx.AsyncClient, zone: str
    ) -> None:
        before = await dump(world)

        response = await client.put(
            "/api/preferences",
            headers=OWNER_HEADERS,
            json={
                "profile": {**PROFILE, "timezone": zone},
                "interests": {"topics": ["agents"]},
            },
        )

        assert response.status_code == 400
        assert response.json() == {"error": "unknown timezone"}
        assert await dump(world) == before

    @pytest.mark.parametrize(
        "profile",
        [
            {**PROFILE, "digest_style": "long"},
            {**PROFILE, "extra": 1},
            {key: value for key, value in PROFILE.items() if key != "email"},
        ],
    )
    async def test_a_malformed_profile_is_refused(
        self, client: httpx.AsyncClient, profile: dict[str, object]
    ) -> None:
        response = await client.put(
            "/api/preferences", headers=OWNER_HEADERS, json={"profile": profile}
        )

        assert response.status_code == 422

    async def test_interests_alone_are_stored_and_the_profile_is_left(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        response = await client.put(
            "/api/preferences",
            headers=OWNER_HEADERS,
            json={
                "interests": {
                    "topics": ["agents"],
                    "technical_depth": "deep",
                    "topic_weights": {"models": 1.3},
                }
            },
        )

        assert response.status_code == 200
        assert response.json()["profile"] == PROFILE
        assert response.json()["interests"]["topics"] == ["agents"]
        assert response.json()["interests"]["technical_depth"] == "deep"
        assert response.json()["interests"]["topic_weights"] == {"models": 1.3}
        rows = await world.database.fetch_all("SELECT key FROM preferences")
        assert [row["key"] for row in rows] == ["interests"]

    async def test_a_stored_profile_is_what_the_next_read_returns(
        self, client: httpx.AsyncClient
    ) -> None:
        changed = {
            "email": "new@example.org",
            "timezone": "Asia/Shanghai",
            "delivery_hour": 7,
            "digest_style": "deep",
        }

        await client.put(
            "/api/preferences", headers=OWNER_HEADERS, json={"profile": changed}
        )

        body = (await client.get("/api/preferences", headers=OWNER_HEADERS)).json()

        assert body["profile"] == changed


def _is_run(task: asyncio.Task[object]) -> bool:
    return task.get_name().startswith("run-")


async def wait_until_finished(world: World) -> None:
    for _ in range(500):
        runs = await world.ctx.runs.list_recent(limit=1)
        lease = await world.database.fetch_all("SELECT * FROM run_lease")

        # The task of a manual run outlives its lease by the check of the invariants,
        # and the API refuses a new run until the task is done.
        tasks = [
            task for task in asyncio.all_tasks() if _is_run(task) and not task.done()
        ]

        if (
            len(lease) == 0
            and (len(runs) == 0 or runs[0].finished_at is not None)
            and len(tasks) == 0
        ):
            return

        await asyncio.sleep(0.01)  # smell: polls a background task of the app

    raise AssertionError("the run did not finish")


class TestRuns:
    async def test_no_run_yet_lists_nothing(self, client: httpx.AsyncClient) -> None:
        response = await client.get("/api/runs", headers=OWNER_HEADERS)

        assert response.json() == {"runs": []}

    async def test_a_run_is_listed_with_its_detail(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        world.new_items("alpha", 2)
        outcome = await world.run()

        body = (await client.get("/api/runs", headers=OWNER_HEADERS)).json()

        assert body == {
            "runs": [
                {
                    "id": "id-0001",
                    "started_at": "2026-11-02T09:00:00Z",
                    "finished_at": "2026-11-02T09:00:00Z",
                    "stage": "deliver",
                    "outcome": "sent",
                    "detail": "sent",
                    "digest_id": outcome.digest_id,
                }
            ]
        }

    @pytest.mark.parametrize(
        ("limit", "expected"),
        [(None, 10), (-1, 1), (0, 1), (1, 1), (100, 100), (101, 100)],
    )
    async def test_the_limit_is_held_between_1_and_100(
        self,
        world: World,
        client: httpx.AsyncClient,
        limit: int | None,
        expected: int,
    ) -> None:
        for number in range(102):
            await world.ctx.runs.start(
                f"run-{number:03d}",
                now=world.clock.now() + timedelta(minutes=number),
            )

        response = await client.get(
            "/api/runs",
            headers=OWNER_HEADERS,
            params={} if limit is None else {"limit": limit},
        )

        ids = [run["id"] for run in response.json()["runs"]]
        assert ids == [f"run-{101 - index:03d}" for index in range(expected)]

    @pytest.mark.requirement("S1")
    async def test_a_second_run_is_refused_while_the_first_is_in_progress(
        self, world: World, client: httpx.AsyncClient, gate: GatedAdapter
    ) -> None:
        gate.hold = True

        first = await client.post(
            "/api/runs", headers=OWNER_HEADERS, json={"force": True}
        )

        await asyncio.wait_for(gate.started.wait(), timeout=5)

        second = await client.post(
            "/api/runs", headers=OWNER_HEADERS, json={"force": True}
        )

        in_progress = await world.ctx.runs.list_recent(limit=5)
        gate.release.set()
        await wait_until_finished(world)

        third = await client.post(
            "/api/runs", headers=OWNER_HEADERS, json={"force": True}
        )

        await wait_until_finished(world)

        assert first.status_code == 202
        assert first.json() == {"run_id": "id-0001"}
        assert second.status_code == 409
        assert second.json() == {"error": "a run is already in progress"}
        assert [(run.id, run.outcome) for run in in_progress] == [("id-0001", None)]
        assert third.status_code == 202
        assert third.json() == {"run_id": "id-0002"}
        finished = await world.ctx.runs.list_recent(limit=5)

        assert {run.id: run.outcome for run in finished} == {
            "id-0001": RunStatus.SKIPPED,
            "id-0002": RunStatus.SKIPPED,
        }

    async def test_a_manual_run_fetches_with_the_adapters_of_its_context(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        """Desk check, item 19. The test hands the run its sources the way every
        other test of the pipeline does, through the world, and replaces nothing."""

        world.new_items("alpha", 1)
        world.new_items("beta", 1)

        response = await client.post(
            "/api/runs", headers=OWNER_HEADERS, json={"force": True}
        )

        await wait_until_finished(world)

        assert response.status_code == 202
        assert sorted(world.adapter.fetched) == ["alpha", "beta", "gamma"]
        (run,) = await world.ctx.runs.list_recent(limit=1)
        assert run.outcome is RunStatus.SENT
        assert len(world.email.delivered) == 1

    @pytest.mark.requirement("FR7.1")
    async def test_a_run_without_force_follows_the_schedule(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        world.clock.set(world.clock.now().replace(hour=3))

        response = await client.post("/api/runs", headers=OWNER_HEADERS, json={})
        await wait_until_finished(world)

        assert response.status_code == 202
        assert await world.ctx.runs.list_recent(limit=1) == []

    @pytest.mark.parametrize(
        "body", [{"force": "always"}, {"dry_run": 3}, {"extra": True}, []]
    )
    async def test_a_malformed_request_starts_nothing(
        self, world: World, client: httpx.AsyncClient, body: object
    ) -> None:
        response = await client.post("/api/runs", headers=OWNER_HEADERS, json=body)

        assert response.status_code == 422
        assert world.ids.new() == "id-0001"

    @pytest.mark.requirement("S1")
    async def test_shutdown_cancels_the_run_which_records_it_and_frees_the_lease(
        self, tmp_path: Path
    ) -> None:
        world = await build_world(database_path=str(tmp_path / "service.sqlite"))
        gate = gated(world)
        gate.hold = True

        async with api_client(world) as client:
            started = await client.post(
                "/api/runs", headers=OWNER_HEADERS, json={"force": True}
            )

            await asyncio.wait_for(gate.started.wait(), timeout=5)

        (run,) = await world.ctx.runs.list_recent(limit=5)
        lease = await world.database.fetch_all("SELECT * FROM run_lease")
        await world.close()

        assert started.status_code == 202

        assert (run.id, run.outcome, run.stage) == (
            "id-0001",
            RunStatus.CANCELLED,
            "fetch",
        )

        assert run.finished_at is not None
        assert lease == []
