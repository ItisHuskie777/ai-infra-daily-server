import httpx
import pytest

from app import settings
from app.web import access
from app.web import preferences
from tests.web.site import ANN
from tests.web.site import BOB
from tests.web.site import ORIGIN
from tests.web.site import Site

type Json = dict[str, object]


async def _headers(browser: httpx.AsyncClient) -> dict[str, str]:
    me = (await browser.get("/api/me")).json()

    return {**ORIGIN, access.CSRF_HEADER: me["csrf_token"]}


def _update(**changes: object) -> Json:
    return {
        "timezone": "Europe/Warsaw",
        "delivery_hour": 7,
        "digest_style": "deep",
        "interests": {"keywords_include": ["inference"]},
        "version": 0,
        **changes,
    }


class TestPreferences:
    async def test_a_change_is_stored_and_raises_the_version(self, site: Site) -> None:
        browser = await site.member()

        answer = await browser.put(
            "/api/me", json=_update(), headers=await _headers(browser)
        )

        me = (await browser.get("/api/me")).json()
        assert answer.status_code == 200
        assert me["email"] == ANN
        assert (me["timezone"], me["delivery_hour"]) == ("Europe/Warsaw", 7)
        assert me["interests"]["keywords_include"] == ["inference"]
        assert me["version"] == 1

    async def test_a_change_from_an_old_version_is_refused(self, site: Site) -> None:
        browser = await site.member()
        headers = await _headers(browser)
        await browser.put("/api/me", json=_update(), headers=headers)

        answer = await browser.put(
            "/api/me", json=_update(delivery_hour=9), headers=headers
        )

        assert (answer.status_code, answer.json()) == (
            409,
            {"error": "version_conflict"},
        )

        assert await site.value("SELECT delivery_hour FROM users") == 7

    @pytest.mark.parametrize(
        ("change", "error"),
        [
            ({"timezone": "Mars/Olympus"}, "unknown_timezone"),
            ({"delivery_hour": 24}, "invalid_hour"),
            (
                {"interests": {"keywords_include": ["x"] * 51}},
                "too_many_interests",
            ),
            ({"interests": {"topics": ["x" * 101]}}, "invalid_interest"),
            ({"interests": {"keywords_exclude": ["a\nb"]}}, "invalid_interest"),
            ({"interests": {"keywords_exclude": [""]}}, "invalid_interest"),
            ({"interests": {"topic_weights": {"models": 9}}}, "invalid_topic_weight"),
        ],
    )
    async def test_a_value_out_of_bounds_is_refused(
        self, site: Site, change: Json, error: str
    ) -> None:
        browser = await site.member()

        answer = await browser.put(
            "/api/me", json=_update(**change), headers=await _headers(browser)
        )

        assert (answer.status_code, answer.json()) == (400, {"error": error})
        assert await site.value("SELECT interests_version FROM users") == 0

    async def test_an_answer_to_a_malformed_request_repeats_no_value(
        self, site: Site
    ) -> None:
        browser = await site.member()

        answer = await browser.put(
            "/api/me",
            json=_update(digest_style="private words"),
            headers=await _headers(browser),
        )

        assert answer.status_code == 422
        assert answer.json() == {"error": "invalid_request", "fields": ["digest_style"]}


class TestSources:
    async def test_a_reader_mutes_and_weighs_a_source_alone(self, site: Site) -> None:
        await site.add_source("alpha", "Alpha")
        await site.add_source("beta", "Beta")
        ann, bob = await site.member(), await site.member(BOB)

        changed = await ann.patch(
            "/api/me/sources",
            json={"sources": [{"source_id": "beta", "weight": 1.5, "muted": True}]},
            headers=await _headers(ann),
        )

        mine = {row["source_id"]: row for row in changed.json()["sources"]}
        theirs = (await bob.get("/api/me/sources")).json()["sources"]
        assert (mine["beta"]["weight"], mine["beta"]["muted"]) == (1.5, True)
        assert (mine["alpha"]["weight"], mine["alpha"]["muted"]) == (1.0, False)
        assert not any(row["muted"] for row in theirs)
        assert await site.value("SELECT weight FROM sources WHERE id = 'beta'") == 1

    @pytest.mark.parametrize(
        ("change", "status"),
        [
            ({"source_id": "missing", "muted": True}, 400),
            ({"source_id": "alpha", "weight": 2.1}, 422),
            ({"source_id": "alpha", "weight": 0.1}, 422),
        ],
    )
    async def test_a_bad_change_leaves_the_others_undone(
        self, site: Site, change: Json, status: int
    ) -> None:
        await site.add_source()
        browser = await site.member()

        answer = await browser.patch(
            "/api/me/sources",
            json={"sources": [{"source_id": "alpha", "muted": True}, change]},
            headers=await _headers(browser),
        )

        assert answer.status_code == status
        assert await site.value("SELECT count(*) FROM user_sources") == 0


class TestOtherReaders:
    async def test_no_route_shows_or_changes_anything_of_another_reader(
        self, site: Site
    ) -> None:
        """Bob uses every route there is under `/api/me`; nothing of Ann moves."""

        await site.add_source()
        ann, bob = await site.member(), await site.member(BOB)
        ann_id = await site.user_id(ANN)
        await site.add_delivery(ann_id, date="2020-02-20")

        await ann.patch(
            "/api/me/sources",
            json={"sources": [{"source_id": "alpha", "muted": True}]},
            headers=await _headers(ann),
        )

        before = await _rows_of(site, ann_id)
        headers = await _headers(bob)

        requests = {
            ("GET", "/api/me"): None,
            ("PUT", "/api/me"): _update(),
            ("GET", "/api/me/sources"): None,
            ("PATCH", "/api/me/sources"): {
                "sources": [{"source_id": "alpha", "weight": 2.0}]
            },
            ("GET", "/api/me/deliveries"): None,
            ("GET", "/api/me/export"): None,
            ("DELETE", "/api/me"): None,
        }

        for (method, path), body in requests.items():
            answer = await bob.request(
                method,
                path,
                params={"user_id": ann_id, "email": ANN},
                json=body,
                headers=headers,
            )

            assert answer.status_code == 200

            assert not any(
                private in answer.text for private in (ANN, ann_id, "2020-02-20")
            )

        assert set(requests) == _api_routes(bob)
        assert await _rows_of(site, ann_id) == before

    async def test_every_route_needs_a_session(self, site: Site) -> None:
        stranger = site.browser()

        for method, path in _api_routes(stranger):
            body = {"PUT": _update(), "PATCH": {"sources": []}}.get(method)
            answer = await stranger.request(method, path, json=body)

            assert (answer.status_code, answer.json()) == (
                401,
                {"error": "not_signed_in"},
            )


async def _rows_of(site: Site, user_id: str) -> list[tuple[str, ...]]:
    return [
        row for rows in (await site.dump()).values() for row in rows if user_id in row
    ]


def _api_routes(browser: httpx.AsyncClient) -> set[tuple[str, str]]:
    from app.web import user_api  # noqa: PLC0415

    return {
        (method, route.path)  # type: ignore[attr-defined]  # Every one is an API route.
        for route in user_api.router.routes
        for method in route.methods  # type: ignore[attr-defined]  # As above.
    }


class TestExport:
    async def test_it_has_what_is_stored_and_no_credential(self, site: Site) -> None:
        browser = await site.member()
        await site.add_delivery(await site.user_id())

        answer = await browser.get("/api/me/export")

        exported = answer.json()
        exported.pop("exported_at")
        assert "attachment" in answer.headers["content-disposition"]
        assert answer.headers["cache-control"] == "no-store"
        assert exported["users"][0]["email"] == ANN
        assert exported["consents"][0]["ip"] == "203.0.113.7"
        assert exported["deliveries"][0]["subject"] == "News"
        columns = {name for rows in exported.values() for row in rows for name in row}

        assert not any(
            word in name
            for name in columns
            for word in ("token", "hash", "hmac", "payload")
        )

        assert not any(token in answer.text for token in site.private - {ANN})

    async def test_export_and_deletion_need_a_recent_login(self, site: Site) -> None:
        browser = await site.member()
        headers = await _headers(browser)

        await site.store.execute(
            "UPDATE sessions SET authenticated_at = app_now_plus(-960)"
        )

        exported = await browser.get("/api/me/export")
        deleted = await browser.delete("/api/me", headers=headers)

        page = await browser.post(
            "/account",
            data={
                "csrf": headers[access.CSRF_HEADER],
                "action": "delete",
                "sure": "yes",
            },
            headers=ORIGIN,
        )

        assert [exported.status_code, deleted.status_code] == [403, 403]
        assert exported.json() == {"error": "recent_login_required"}
        assert page.headers["location"] == "/login?to=account"
        assert await site.value("SELECT status FROM users") == "active"


async def test_a_body_over_the_limit_is_refused(site: Site) -> None:
    answer = await site.browser().post(
        "/signup", content=b"x" * (settings.MAX_REQUEST_BYTES + 1), headers=ORIGIN
    )

    assert answer.status_code == 413
    assert answer.headers["x-frame-options"] == "DENY"
    assert preferences.MAX_ENTRIES * preferences.MAX_ENTRY_LENGTH * 6 < 65_536
