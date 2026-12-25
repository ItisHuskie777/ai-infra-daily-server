import httpx
import pytest
from fastapi import FastAPI

from app import settings
from app.web import account_routes
from app.web import link_routes
from app.web import user_api
from app.web.app import create_public_app
from tests.instrumentation import accessibility
from tests.instrumentation.accessibility import Page
from tests.web.site import ORIGIN
from tests.web.site import Site

_CONTROLS = {"input", "select", "textarea"}


async def _links(site: Site, user_id: str) -> dict[str, str]:
    """Every page a token opens, with a token it accepts."""

    delivery_id = await site.add_delivery(user_id)
    owner = {"user_id": user_id, "delivery_id": delivery_id}

    return {
        "/feedback": site.action_token(
            "feedback", "mute_source", "e", "alpha", **owner
        ),
        "/quiz": site.action_token("quiz", "depth", "more", **owner),
        "/unsubscribe": site.unsubscribe_token(user_id),
    }


def _get_paths(app: FastAPI) -> set[str]:
    routers = (account_routes.router, link_routes.router, user_api.router)

    paths = {
        route.path  # type: ignore[attr-defined]  # Every one is an API route.
        for router in routers
        for route in router.routes
        if "GET" in route.methods  # type: ignore[attr-defined]  # As above.
    }

    assert app.docs_url is None

    return {*paths, "/healthz", "/readyz"}


async def _open_all(
    site: Site, browser: httpx.AsyncClient, *, with_tokens: bool
) -> dict[str, httpx.Response]:
    tokens = await _links(site, await site.user_id()) if with_tokens else {}
    await site.ask(browser, "/login", "ann@example.org")
    tokens["/confirm"] = (await site.mail("ann@example.org")).partition("token=")[2]
    before = await site.dump()

    answers = {
        path: await browser.get(
            path, params={"token": tokens[path]} if path in tokens else {}
        )
        for path in sorted(_get_paths(create_public_app(site.ctx)))
    }

    assert await site.dump() == before

    return answers


class TestGet:
    async def test_no_get_changes_anything_with_a_session_and_valid_tokens(
        self, site: Site
    ) -> None:
        await site.add_source()

        answers = await _open_all(site, await site.member(), with_tokens=True)

        assert {path: answer.status_code for path, answer in answers.items()} == (
            dict.fromkeys(answers, 200)
        )

    async def test_a_head_or_a_get_of_a_post_route_is_refused(self, site: Site) -> None:
        for path in ("/signup", "/logout", "/logout-all", "/webhooks/resend"):
            assert (await site.browser().get(path)).status_code == 405


class TestHeaders:
    async def test_every_answer_has_the_protecting_headers_and_no_script(
        self, site: Site
    ) -> None:
        answers = await _open_all(site, await site.member(), with_tokens=True)

        for answer in answers.values():
            policy = answer.headers["content-security-policy"]
            assert "default-src 'none'" in policy
            assert "form-action 'self'" in policy
            assert "frame-ancestors 'none'" in policy
            assert answer.headers["cache-control"] == "no-store"
            assert answer.headers["x-content-type-options"] == "nosniff"
            assert answer.headers["referrer-policy"] == "no-referrer"
            assert "<script" not in answer.text

    async def test_an_unknown_path_and_the_api_description_are_404(
        self, site: Site
    ) -> None:
        for path in ("/docs", "/openapi.json", "/metrics", "/internal/flags"):
            answer = await site.browser().get(path)
            assert answer.status_code == 404
            assert answer.headers["x-request-id"] != ""

    @pytest.mark.parametrize(
        ("scheme", "expected"), [("https", "max-age=31536000"), ("http", None)]
    )
    async def test_only_a_site_with_https_asks_browsers_to_keep_to_it(
        self,
        site: Site,
        monkeypatch: pytest.MonkeyPatch,
        scheme: str,
        expected: str | None,
    ) -> None:
        monkeypatch.setattr(settings, "PUBLIC_BASE_URL", f"{scheme}://news.example.org")

        answer = await site.browser().get("/")

        assert answer.headers.get("strict-transport-security") == expected


class TestAccessibility:
    async def test_every_page_passes_the_checks(self, site: Site) -> None:
        await site.add_source()
        answers = await _open_all(site, await site.member(), with_tokens=True)

        errors = [
            await site.ask(site.browser(), "/signup", "nonsense"),
            await site.ask(site.browser(), "/login", "nonsense"),
            await site.browser().post("/signup"),
        ]

        pages = [
            answer
            for answer in (*answers.values(), *errors)
            if "text/html" in answer.headers["content-type"]
        ]

        assert len(pages) == 12

        for answer in pages:
            assert accessibility.problems(answer.text) == []
            assert _unlabelled(Page(answer.text)) == []
            assert '<html lang="en">' in answer.text
            assert settings.SUPPORT_EMAIL in answer.text
            assert settings.PRIVACY_URL in answer.text


def _unlabelled(page: Page) -> list[str]:
    labels = {node.attributes.get("for") for node in page.nodes if node.tag == "label"}

    return [
        str(node.attributes)
        for node in page.nodes
        if node.tag in _CONTROLS
        and node.attributes.get("type") != "hidden"
        and "aria-label" not in node.attributes
        and node.attributes.get("id") not in labels
    ]


class TestPreferencePage:
    async def _fields(
        self, site: Site, browser: httpx.AsyncClient, **changes: str
    ) -> dict[str, str]:
        """The form as the page shows it."""

        page = Page((await browser.get("/preferences")).text)
        fields: dict[str, str] = {}

        for node in page.nodes:
            name = node.attributes.get("name", "")

            if node.tag == "input" and node.attributes.get("type") == "hidden":
                fields[name] = node.attributes["value"]
            elif node.tag == "textarea":
                fields[name] = "\n".join(
                    child for child in node.children if isinstance(child, str)
                )
            elif node.tag == "select":
                fields[name] = next(
                    option.attributes["value"]
                    for option in node.walk()
                    if "selected" in option.attributes
                )

        site.private.add(fields["csrf"])

        return {**fields, **changes}

    async def test_saving_the_page_unchanged_keeps_every_preference(
        self, site: Site
    ) -> None:
        await site.add_source()
        browser = await site.member()

        await site.store.execute(
            "UPDATE users SET interests_json = ?",
            (
                '{"keywords_include":["vllm"],"followed_authors":["someone"],'
                '"topic_weights":{"inference":1.12}}',
            ),
        )

        user_id = await site.user_id()
        before = await site.ctx.users.find_by_id(user_id)

        answer = await browser.post(
            "/preferences", data=await self._fields(site, browser), headers=ORIGIN
        )

        after = await site.ctx.users.find_by_id(user_id)
        assert answer.headers["location"] == "/preferences?saved=1"
        assert before is not None
        assert after is not None
        assert after.interests == before.interests
        assert await site.value("SELECT count(*) FROM user_sources") == 0

    async def test_a_change_of_everything_is_saved(self, site: Site) -> None:
        await site.add_source()
        browser = await site.member()

        fields = await self._fields(
            site,
            browser,
            **{
                "timezone": "Asia/Shanghai",
                "delivery_hour": "6",
                "digest_style": "brief",
                "keywords_include": "vLLM\n\n  agents \nvLLM",
                "topic:inference": "1.6",
                "weight:alpha": "1.5",
                "muted:alpha": "yes",
            },
        )

        await browser.post("/preferences", data=fields, headers=ORIGIN)

        user = await site.ctx.users.find_by_id(await site.user_id())
        [source] = await site.ctx.user_sources.list_for(await site.user_id())
        assert user is not None
        assert (user.timezone, user.delivery_hour) == ("Asia/Shanghai", 6)
        assert user.interests.keywords_include == ("vLLM", "agents")
        assert list(user.interests.topic_weights.values()) == [1.6]
        assert (source.weight, source.muted) == (1.5, True)

    async def test_two_open_pages_do_not_overwrite_each_other(self, site: Site) -> None:
        browser = await site.member()
        first = await self._fields(site, browser, delivery_hour="6")
        second = await self._fields(site, browser, delivery_hour="9")

        await browser.post("/preferences", data=first, headers=ORIGIN)
        answer = await browser.post("/preferences", data=second, headers=ORIGIN)

        assert answer.status_code == 409
        assert "changed since you opened this page" in answer.text
        assert await site.value("SELECT delivery_hour FROM users") == 6

    @pytest.mark.parametrize(
        "change",
        [
            {"timezone": "Mars"},
            {"delivery_hour": "-1"},
            {"delivery_hour": "\u0663"},
            {"digest_style": "endless"},
            {"topic:inference": "nan"},
            {"topic:inference": "9"},
            {"weight:alpha": "99"},
            {"keywords_include": "x" * 101},
            {"keywords_include": "\n".join(f"w{number}" for number in range(51))},
            {"version": ""},
        ],
    )
    async def test_a_value_the_page_does_not_offer_saves_nothing(
        self, site: Site, change: dict[str, str]
    ) -> None:
        await site.add_source()
        browser = await site.member()
        fields = await self._fields(site, browser, **change)

        answer = await browser.post("/preferences", data=fields, headers=ORIGIN)

        assert answer.status_code in {400, 409}
        assert 'role="alert"' in answer.text
        assert await site.value("SELECT interests_version FROM users") == 0

    async def test_what_a_reader_wrote_is_shown_as_text(self, site: Site) -> None:
        browser = await site.member()
        script = "<script>alert(1)</script>"

        await browser.post(
            "/preferences",
            data=await self._fields(site, browser, keywords_include=script),
            headers=ORIGIN,
        )

        page = (await browser.get("/preferences")).text

        assert "&lt;script&gt;" in page
        assert script not in page
