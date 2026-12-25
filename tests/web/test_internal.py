import json

import pytest

from app import settings
from app.adapters.database import ImplementsDatabase
from app.web import readiness
from tests.fakes.database import FaultyDatabase
from tests.instrumentation import logs
from tests.web.site import Site
from tests.web.site import open_site

_TOKEN = settings.OPERATOR_TOKENS[-1]
_BEARER = {"authorization": f"Bearer {_TOKEN}"}


async def _entries(site: Site) -> list[tuple[object, object, object]]:
    rows = await site.store.fetch_all(
        "SELECT actor, action, detail_json FROM audit_log ORDER BY created_at, id"
    )

    return [
        (row["actor"], row["action"], json.loads(str(row["detail_json"])))
        for row in rows
    ]


class TestOperatorRoutes:
    async def test_a_flag_is_changed_and_audited(self, site: Site) -> None:
        site.private.add(_TOKEN)

        answer = await site.scraper().post(
            "/internal/flags",
            json={"flag": "delivery_paused", "value": True},
            headers=_BEARER,
        )

        index = len(settings.OPERATOR_TOKENS) - 1
        assert answer.json() == {"flag": "delivery_paused", "value": True}

        assert (
            await site.value(
                "SELECT value FROM system_flags WHERE name = 'delivery_paused'"
            )
            == 1
        )

        assert await _entries(site) == [
            (
                f"operator-token-{index}",
                "internal.flags",
                {
                    "token_index": index,
                    "address": "198.51.100.4",
                    "flag": "delivery_paused",
                    "value": True,
                },
            )
        ]

    async def test_a_wrong_token_is_refused_and_audited(self, site: Site) -> None:
        change = {"flag": "delivery_paused", "value": True}

        for headers in ({}, {"authorization": "Bearer wrong"}, {"authorization": ""}):
            for path in ("/internal/flags", "/internal/content-run"):
                answer = await site.scraper().post(path, json=change, headers=headers)
                assert answer.status_code == 401

        entries = await _entries(site)
        assert len(entries) == 6
        assert {entry[0] for entry in entries} == {"refused"}
        assert await site.value("SELECT count(*) FROM system_flags") == 0

    async def test_a_malformed_call_is_audited_and_changes_nothing(
        self, site: Site
    ) -> None:
        site.private.add(_TOKEN)

        codes = [
            (
                await site.scraper().post(
                    "/internal/flags", content=b'{"flag":"other"}', headers=headers
                )
            ).status_code
            for headers in (_BEARER, {})
        ]

        assert codes == [422, 401]
        assert len(await _entries(site)) == 2
        assert await site.value("SELECT count(*) FROM system_flags") == 0

    async def test_a_content_run_cannot_be_started_and_says_so(
        self, site: Site
    ) -> None:
        answer = await site.scraper().post("/internal/content-run", headers=_BEARER)

        assert answer.status_code == 501
        assert answer.json()["error"] == "not_implemented"
        assert [entry[1] for entry in await _entries(site)] == ["internal.content-run"]

    async def test_without_operator_tokens_there_are_no_such_routes(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "OPERATOR_TOKENS", ())

        assert (await site.scraper().post("/internal/flags")).status_code == 404
        assert (await site.scraper().get("/metrics")).status_code == 200


class TestMetrics:
    async def test_requests_are_counted_by_route_and_never_by_path(
        self, site: Site
    ) -> None:
        browser = site.browser()
        await browser.get("/feedback", params={"token": "secret-looking"})
        await browser.get("/some/path/of/a/scanner")

        text = (await site.scraper().get("/metrics")).text

        assert 'route="/feedback"' in text
        assert 'route="other"' in text
        assert "scanner" not in text
        assert "secret-looking" not in text


class TestHealth:
    async def test_the_process_is_alive_without_a_database_and_not_ready(
        self, store: ImplementsDatabase, caplog: pytest.LogCaptureFixture
    ) -> None:
        async with open_site(_Broken(store)) as site:
            alive = await site.browser().get("/healthz")
            ready = await site.browser().get("/readyz")

        assert (alive.status_code, ready.status_code) == (200, 503)

        assert (
            logs.interface_record(caplog, "Not ready: the database cannot be read.")[
                "error"
            ]
            == "ConnectionRefusedError"
        )

    @pytest.mark.parametrize(
        ("newest", "status"),
        [("0002", 200), ("0001", 503), ("0099", 200), ("0100", 503)],
    )
    async def test_it_is_ready_for_a_range_of_schemas(
        self,
        site: Site,
        newest: str,
        status: int,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def current() -> int:
            return int(newest)

        monkeypatch.setattr(
            type(site.ctx.schema_version), "current", lambda _: current()
        )

        assert (await site.browser().get("/readyz")).status_code == status

    async def test_another_schema_is_logged_with_the_range(
        self,
        site: Site,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(readiness, "SCHEMA_MIN", 50)

        await site.browser().get("/readyz")

        record = logs.interface_record(
            caplog, "Not ready: the schema is not one this code knows."
        )

        assert (record["minimum"], record["maximum"]) == (50, 99)


class _Broken(FaultyDatabase):
    async def fetch_one(self, sql: str, params: object = ()) -> None:  # type: ignore[override]  # Narrower on purpose.
        raise ConnectionRefusedError("db.internal:5432")
