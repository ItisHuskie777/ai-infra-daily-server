"""The public and the internal application over a real store, with browsers that keep
cookies as a browser does. Mail is read from the outbox, where the service puts it."""

import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import date as date_type
from datetime import datetime
from datetime import timedelta

import httpx

from app import keys
from app import links
from app import settings
from app import texts
from app.adapters import clock
from app.adapters.database import ImplementsDatabase
from app.adapters.ids import TimeOrderedIds
from app.keys import Keyrings
from app.links import ActionClaims
from app.links import FeedbackClaims
from app.links import QuizClaims
from app.models import FeedbackSignal
from app.models import QuizQuestion
from app.models import ReaderLanguage
from app.outbox_payload import OutboxPayload
from app.repositories.suppressions import SuppressionReason
from app.web import context
from app.web import webhook
from app.web.app import create_internal_app
from app.web.app import create_public_app
from app.web.context import WebContext
from tests.instrumentation.accessibility import Page

BASE_URL = "https://news.example.org"
ORIGIN = {"origin": BASE_URL}
CONSENT = texts.texts_in(ReaderLanguage.EN).pages.consent
CONSENT_VERSION = texts.texts_in(ReaderLanguage.EN).pages.consent_version
ANN = "ann@example.org"
BOB = "bob@example.org"
# Every table the web process may write.
WRITTEN = (
    "users",
    "consents",
    "identities",
    "login_tokens",
    "sessions",
    "rate_limits",
    "suppressions",
    "user_sources",
    "deliveries",
    "outbox",
    "reactions",
    "email_events",
    "audit_log",
    "system_flags",
    "sources",
)
_HIDDEN = re.compile(r'<input type="hidden" name="(\w+)" value="([^"]*)">')
_CSRF = re.compile(r'name="csrf" value="([0-9a-f]+)"')


def set_cookie(browser: httpx.AsyncClient, name: str, value: str) -> None:
    """Replaces the cookie of the site, where httpx alone would keep both."""

    browser.cookies.set(name, value, domain="news.example.org", path="/")


def keyrings() -> Keyrings:
    return keys.create_keyrings(
        secret_keys=settings.SECRET_KEYS, email_hmac_keys=settings.EMAIL_HMAC_KEYS
    )


@dataclass
class Site:
    ctx: WebContext
    # For the test itself, which may look at and change everything.
    store: ImplementsDatabase
    # What an operator command is given: on PostgreSQL, the role it has.
    operated: ImplementsDatabase
    # Everything that must not be found in a log: tokens, cookies, addresses.
    private: set[str] = field(default_factory=set)
    _open: list[httpx.AsyncClient] = field(default_factory=list)

    def operator(self, keyrings: Keyrings) -> WebContext:
        return context.create_context(
            self.operated, clock=self.ctx.clock, ids=self.ctx.ids, keyrings=keyrings
        )

    def browser(self, *, peer: str = "203.0.113.7") -> httpx.AsyncClient:
        return self._client(create_public_app(self.ctx), peer)

    def scraper(self, *, peer: str = "198.51.100.4") -> httpx.AsyncClient:
        return self._client(create_internal_app(self.ctx), peer)

    def _client(self, app: object, peer: str) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=app, client=(peer, 40_000))  # type: ignore[arg-type]  # It is an ASGI application.
        client = httpx.AsyncClient(transport=transport, base_url=BASE_URL)
        self._open.append(client)

        return client

    async def close(self) -> None:
        for client in self._open:
            self.private.update(client.cookies.values())
            await client.aclose()

    async def value(self, sql: str, *params: object) -> object:
        row = await self.store.fetch_one(sql, params)

        return None if row is None else next(iter(row.values()))

    async def mail(self, email: str) -> str:
        """The link in the newest mail to the address."""

        row = await self.store.fetch_one(
            "SELECT payload_json FROM outbox WHERE email = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (email,),
        )

        assert row is not None, "no mail"
        url = OutboxPayload.model_validate_json(str(row["payload_json"])).url
        self.private.add(url.partition("token=")[2])

        return url

    async def code(self, email: str) -> str:
        """The code in the newest mail to the address."""

        row = await self.store.fetch_one(
            "SELECT payload_json FROM outbox WHERE email = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (email,),
        )

        assert row is not None, "no mail"
        code = OutboxPayload.model_validate_json(str(row["payload_json"])).code
        self.private.add(code)

        return code

    async def ask(
        self, browser: httpx.AsyncClient, path: str, email: str
    ) -> httpx.Response:
        self.private.add(email)

        return await browser.post(path, data={"email": email}, headers=ORIGIN)

    async def follow(self, browser: httpx.AsyncClient, url: str) -> httpx.Response:
        """Presses the button of the page the link opens, with the fields of that page
        and no script. Where the page has no button, somebody posts the token anyway."""

        opened = await browser.get(url)
        fields = dict(_HIDDEN.findall(opened.text))

        return await browser.post(
            "/confirm",
            data={"token": url.partition("token=")[2], **fields},
            headers=ORIGIN,
        )

    async def member(self, email: str = ANN) -> httpx.AsyncClient:
        """A browser that has signed up, confirmed and is logged in."""

        browser = self.browser()
        await self.ask(browser, "/signup", email)
        entered = await self.follow(browser, await self.mail(email))
        assert entered.headers["location"] == "/preferences"

        return browser

    async def csrf(self, browser: httpx.AsyncClient) -> str:
        found = _CSRF.search((await browser.get("/account")).text)
        assert found is not None

        return found[1]

    async def form(self, browser: httpx.AsyncClient, **changes: str) -> dict[str, str]:
        """The form of the preferences as a browser would send it."""

        page = Page((await browser.get("/preferences")).text)
        fields: dict[str, str] = {}

        for node in page.nodes:
            name = node.attributes.get("name", "")

            if node.tag == "input" and (
                node.attributes.get("type") == "hidden" or "checked" in node.attributes
            ):
                fields[name] = node.attributes["value"]
            elif node.tag == "textarea":
                # A browser drops the line break after the tag, as HTML says.
                fields[name] = "".join(
                    child for child in node.children if isinstance(child, str)
                ).removeprefix("\n")
            elif node.tag == "select":
                fields[name] = next(
                    option.attributes["value"]
                    for option in node.walk()
                    if "selected" in option.attributes
                )

        self.private.add(fields["csrf"])

        return {**fields, **changes}

    async def user_id(self, email: str = ANN) -> str:
        return str(await self.value("SELECT id FROM users WHERE email = ?", email))

    async def expire(self, table: str) -> None:
        await self.store.execute(f"UPDATE {table} SET expires_at = app_now_plus(-1)")

    async def add_source(self, source_id: str = "alpha", name: str = "Alpha") -> None:
        await self.store.execute(
            "INSERT INTO sources (id, name, kind, category, language, config_json, "
            "created_at, updated_at) VALUES (?, ?, 'rss', 'media', 'en', "
            '\'{"kind":"rss","url":"https://alpha.example.org/feed"}\', '
            "app_now(), app_now())",
            (source_id, name),
        )

    async def add_delivery(
        self,
        user_id: str,
        *,
        date: str = "2026-12-24",
        state: str = "sent",
        message_id: str | None = None,
    ) -> str:
        delivery_id = f"{user_id}:{date}"

        await self.store.execute(
            "INSERT INTO deliveries (id, user_id, local_date, state, available_at, "
            "due_at, expires_at, subject, provider_message_id, created_at) VALUES "
            "(?, ?, ?, ?, app_now(), app_now(), app_now_plus(3600), 'News', ?, "
            "app_now())",
            (delivery_id, user_id, date, state, message_id),
        )

        return delivery_id

    async def add_edition(self, edition_id: str, *, event_id: str) -> None:
        await self.store.execute(
            "INSERT INTO editions (id, run_id, state, created_at, published_at, "
            "released_at, entry_count) "
            "VALUES (?, 'run-1', 'published', app_now(), app_now(), app_now(), 1)",
            (edition_id,),
        )

        await self.store.execute(
            "INSERT INTO edition_entries (edition_id, event_id, signature, "
            "summary_signature, section, rank, score, topics_json, item_ids_json, "
            "signals_json, view_json, title_key) "
            "VALUES (?, ?, 's', 's', 'models', 0, 0.5, '[]', '[]', '{}', '{}', 't')",
            (edition_id, event_id),
        )

    async def add_story(self, event_id: str = "event-1") -> None:
        await self.store.execute(
            "INSERT INTO events (id, title, created_at, updated_at) "
            "VALUES (?, 'T', app_now(), app_now())",
            (event_id,),
        )

        await self.store.execute(
            "INSERT INTO event_summaries (event_id, signature, headline, summary, "
            "language, payload_json, item_ids_json, item_kinds_json, topics_json, "
            "title_key, created_at) VALUES (?, 's', 'Quantised inference arrives', "
            "'S', 'en', '{}', '[]', '{}', '[\"inference\"]', 't', app_now())",
            (event_id,),
        )

    def feedback_token(
        self,
        signal: FeedbackSignal,
        event_id: str = "event-1",
        source_id: str | None = "alpha",
        *,
        user_id: str,
        date: str = "2026-12-24",
        lifetime: timedelta = timedelta(days=1),
    ) -> str:
        return self._signed(
            FeedbackClaims(
                user_id=user_id,
                local_date=date_type.fromisoformat(date),
                expires_at=datetime.now(tz=UTC) + lifetime,
                signal=signal,
                event_id=event_id,
                source_tag="" if source_id is None else links.source_tag(source_id),
            )
        )

    def quiz_token(
        self,
        question: QuizQuestion,
        answer: str,
        *,
        user_id: str,
        date: str = "2026-12-24",
        lifetime: timedelta = timedelta(days=1),
    ) -> str:
        return self._signed(
            QuizClaims(
                user_id=user_id,
                local_date=date_type.fromisoformat(date),
                expires_at=datetime.now(tz=UTC) + lifetime,
                question=question,
                answer=answer,
            )
        )

    def _signed(self, claims: ActionClaims) -> str:
        token = links.sign_action(self.ctx.keys.link[0], claims)
        self.private.add(token)

        return token

    def unsubscribe_token(self, user_id: str) -> str:
        token = links.sign_unsubscribe(self.ctx.keys.link[0], user_id)
        self.private.add(token)

        return token

    async def dump(self) -> dict[str, list[tuple[str, ...]]]:
        """Every row of every table the web process may write."""

        return {
            table: sorted(
                tuple(str(value) for value in row.values())
                for row in await self.store.fetch_all(f"SELECT * FROM {table}")
            )
            for table in WRITTEN
        }


@asynccontextmanager
async def open_site(
    store: ImplementsDatabase,
    *,
    served: ImplementsDatabase | None = None,
    operated: ImplementsDatabase | None = None,
) -> AsyncGenerator[Site]:
    site = Site(
        ctx=context.create_context(
            served or store,
            clock=clock.default(),
            ids=TimeOrderedIds(),
            keyrings=keyrings(),
        ),
        store=store,
        operated=operated or store,
    )

    yield site

    await site.close()


async def suppress(
    site: Site,
    user_id: str,
    reason: SuppressionReason = SuppressionReason.HARD_BOUNCE,
) -> None:
    """What the webhook does about a dead address or a complaint."""

    async with site.ctx.database.atomic():
        user = await site.ctx.users.lock(user_id)
        assert user is not None
        assert user.email is not None
        await webhook._suppress(site.ctx, user.email, user, reason)
