"""Category partition on the state of the database behind `GET /api/health`: no run
yet, a run that sent, a run that failed.

The route is public, so the tests also check that it gives away nothing but the
stage and outcome of the last run.
"""

from datetime import timedelta

import httpx

from app.models import RunStatus
from tests.fakes.world import World


class TestHealth:
    async def test_before_any_run_there_is_no_last_run(
        self, client: httpx.AsyncClient
    ) -> None:
        response = await client.get("/api/health")

        assert response.status_code == 200

        assert response.json() == {
            "ok": True,
            "service": "ai-infra-daily",
            "last_sent_date": None,
            "last_run": None,
        }

    async def test_after_a_sent_run_it_reports_the_day_and_the_run(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        world.new_items("alpha", 2)
        outcome = await world.run()

        response = await client.get("/api/health")

        assert outcome.status is RunStatus.SENT

        assert response.json() == {
            "ok": True,
            "service": "ai-infra-daily",
            "last_sent_date": "2026-11-02",
            "last_run": {
                "started_at": "2026-11-02T09:00:00+00:00",
                "finished_at": "2026-11-02T09:00:00+00:00",
                "stage": "deliver",
                "outcome": "sent",
            },
        }

    async def test_after_a_failed_run_no_day_counts_as_sent(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        world.new_items("alpha", 2)
        world.email.fail_next()
        await world.run()

        body = (await client.get("/api/health")).json()

        assert body["last_sent_date"] is None
        assert body["last_run"]["outcome"] == "failed"

        assert set(body["last_run"]) == {
            "started_at",
            "finished_at",
            "stage",
            "outcome",
        }

    async def test_the_newest_run_is_the_one_reported(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        world.new_items("alpha", 2)
        world.email.fail_next()
        await world.run()
        world.clock.advance(timedelta(hours=1))
        await world.run()

        body = (await client.get("/api/health")).json()

        assert body["last_run"]["outcome"] == "sent"
        assert body["last_run"]["started_at"] == "2026-11-02T10:00:00+00:00"
        assert body["last_sent_date"] == "2026-11-02"

    async def test_health_needs_no_token_and_carries_the_security_headers(
        self, client: httpx.AsyncClient
    ) -> None:
        response = await client.get("/api/health")

        assert response.status_code == 200
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == "no-store"
