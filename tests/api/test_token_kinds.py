"""S3b: the two kinds of token do not stand in for each other.

A link token is signed with `FEEDBACK_SECRET` and travels in an email; the owner
token is a setting and travels in a header. A link token that an owner route took
would turn a forwarded email into the owner API, and an owner token that a link
route took would make the confirm pages a way to test guesses of it. Every valid
link token is offered to every owner route, and the owner token is put where each
link route reads a token.

The routes are read from the router, as in `test_owner_api.py`, so a route added
later is covered without anyone adding it here.
"""

import inspect
from datetime import timedelta

import httpx
import pytest
from fastapi.routing import APIRoute

from app import settings
from app.api import routes
from app.models import FeedbackSignal
from app.models import QuizQuestion
from app.pipeline import feedback_token
from tests.api.conftest import dump
from tests.api.test_link_routes import Sent
from tests.api.test_link_routes import quiz_links
from tests.api.test_link_routes import send_digest
from tests.api.test_owner_api import OWNER_ROUTES
from tests.api.test_owner_api import send
from tests.fakes.world import World

# Every route outside the owner router whose handler reads a `token`.
LINK_ROUTES = [
    (method, route.path, sorted(set(inspect.signature(route.endpoint).parameters)))
    for route in routes.router.routes
    if isinstance(route, APIRoute)
    and not route.path.startswith("/api/")
    and "token" in inspect.signature(route.endpoint).parameters
    for method in sorted(route.methods)
]
LINK_TOKEN_KINDS = [f"feedback:{signal.value}" for signal in FeedbackSignal] + [
    "quiz:first link of the email",
    "quiz:signed for a made-up answer",
    "feedback:scope without a target",
]


def link_token(world: World, sent: Sent, kind: str) -> str:
    """A token the service would accept on its own route at this moment."""

    family, _, detail = kind.partition(":")
    valid_for = timedelta(days=settings.FEEDBACK_TOKEN_DAYS)

    if family == "quiz" and detail == "first link of the email":
        return quiz_links(world)[0]["token"]

    if family == "quiz":
        scope = feedback_token.quiz_scope(QuizQuestion.DEPTH.value, "anything")

        return sent.token(scope, valid_for=valid_for, world=world)

    if detail == "scope without a target":
        scope = feedback_token.feedback_scope("more_like_this", None, None, None)

        return sent.token(scope, valid_for=valid_for, world=world)

    return sent.feedback_form(world, detail)["token"]


def link_fields(world: World, sent: Sent, path: str) -> dict[str, str]:
    """The fields of a link the service would apply, so that in the tests below the
    token is the only thing wrong with the request."""

    if path == "/quiz":
        return dict(quiz_links(world)[0])

    return sent.feedback_form(world, "more_like_this")


@pytest.mark.requirement("S3b")
class TestALinkTokenIsNotAnOwnerToken:
    def test_the_kinds_cover_every_signal_and_both_scopes(self) -> None:
        assert len(LINK_TOKEN_KINDS) == len(FeedbackSignal) + 3

        assert {kind.partition(":")[0] for kind in LINK_TOKEN_KINDS} == {
            "feedback",
            "quiz",
        }

    @pytest.mark.parametrize("kind", LINK_TOKEN_KINDS)
    async def test_each_kind_is_a_token_its_own_route_would_take(
        self, world: World, kind: str
    ) -> None:
        """Without this the refusals below could be refusals of a malformed token."""

        sent = await send_digest(world)
        token = link_token(world, sent, kind)

        payload = feedback_token._signed_payload(settings.FEEDBACK_SECRET, token)

        assert isinstance(payload, feedback_token._Payload)
        assert payload.digest_id == sent.digest_id
        assert payload.scope.startswith(kind.partition(":")[0] + ":")

    @pytest.mark.parametrize(("method", "path"), OWNER_ROUTES)
    @pytest.mark.parametrize("kind", LINK_TOKEN_KINDS)
    async def test_no_owner_route_takes_a_link_token_as_bearer(
        self,
        world: World,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        kind: str,
    ) -> None:
        sent = await send_digest(world)
        token = link_token(world, sent, kind)
        before = await dump(world)

        response = await send(
            client, method, path, {"authorization": f"Bearer {token}"}
        )

        assert response.status_code == 401
        assert response.json() == {"detail": "unauthorised"}
        assert await dump(world) == before

    @pytest.mark.parametrize(("method", "path"), OWNER_ROUTES)
    async def test_no_owner_route_takes_the_signing_secret_as_bearer(
        self, world: World, client: httpx.AsyncClient, method: str, path: str
    ) -> None:
        """The other secret of the service. An operator who mixed the two settings up
        would otherwise have a working owner API and no sign of the mistake."""

        before = await dump(world)

        response = await send(
            client,
            method,
            path,
            {"authorization": f"Bearer {settings.FEEDBACK_SECRET}"},
        )

        assert response.status_code == 401
        assert await dump(world) == before


@pytest.mark.requirement("S3b")
class TestTheOwnerTokenIsNotALinkToken:
    def test_the_router_has_the_four_link_routes(self) -> None:
        assert [(method, path) for method, path, _ in LINK_ROUTES] == [
            ("GET", "/feedback"),
            ("POST", "/feedback"),
            ("GET", "/quiz"),
            ("POST", "/quiz"),
        ]

    @pytest.mark.parametrize(
        "path", sorted({path for method, path, _ in LINK_ROUTES if method == "POST"})
    )
    @pytest.mark.parametrize(
        "shape", ["bare", "as bearer text", "as the body of a token", "signed with it"]
    )
    async def test_no_link_route_applies_a_link_whose_token_is_the_owner_token(
        self, world: World, client: httpx.AsyncClient, path: str, shape: str
    ) -> None:
        sent = await send_digest(world)
        fields = link_fields(world, sent, path)

        scope = (
            feedback_token.quiz_scope(fields["question"], fields["answer"])
            if path == "/quiz"
            else feedback_token.feedback_scope(
                fields["signal"], fields["event"], fields["source"], fields["item"]
            )
        )

        token = {
            "bare": settings.OWNER_TOKEN,
            "as bearer text": f"Bearer {settings.OWNER_TOKEN}",
            "as the body of a token": f"{fields['token'].partition('.')[0]}."
            f"{settings.OWNER_TOKEN}",
            # A valid token in every respect but the key: signed for this digest and
            # this action with the owner token in the place of the signing secret.
            "signed with it": feedback_token.sign(
                settings.OWNER_TOKEN,
                digest_id=sent.digest_id,
                expires_at=world.clock.now() + timedelta(days=1),
                scope=scope,
            ),
        }[shape]

        before = await dump(world)

        response = await client.post(path, data={**fields, "token": token})

        assert response.status_code == 400
        assert "This link is not valid." in response.text
        assert await dump(world) == before

    @pytest.mark.parametrize(
        "path", sorted({path for method, path, _ in LINK_ROUTES if method == "GET"})
    )
    async def test_a_confirm_page_opened_with_the_owner_token_changes_nothing(
        self, world: World, client: httpx.AsyncClient, path: str
    ) -> None:
        """A confirm page checks nothing and shows the fields it was given, whatever
        they are; the refusal is at the button. What matters here is that opening it
        does nothing and that the page offers no other way in."""

        sent = await send_digest(world)
        fields = {**link_fields(world, sent, path), "token": settings.OWNER_TOKEN}
        before = await dump(world)

        response = await client.get(path, params=fields)
        pressed = await client.post(path, data=fields)

        assert response.status_code == 200
        assert await dump(world) == before
        assert pressed.status_code == 400

    @pytest.mark.parametrize(("method", "path", "parameters"), LINK_ROUTES)
    async def test_the_owner_token_in_the_header_of_a_link_route_adds_nothing(
        self,
        world: World,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        parameters: list[str],
    ) -> None:
        """A link with no token and the owner's header: being the owner does not
        stand in for the token of the link."""

        sent = await send_digest(world)
        fields = {**link_fields(world, sent, path), "token": ""}
        assert set(fields) <= set(parameters)
        headers = {"authorization": f"Bearer {settings.OWNER_TOKEN}"}
        before = await dump(world)

        if method == "GET":
            response = await client.get(path, params=fields, headers=headers)
        else:
            response = await client.post(path, data=fields, headers=headers)

        assert response.status_code == (200 if method == "GET" else 400)
        assert await dump(world) == before
