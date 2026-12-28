"""`aid import-legacy`: from a file of version 3 to an account that a link confirms.
The files are made with the migrations of version 3, kept beside the fakes."""

import argparse
import asyncio
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from html import unescape
from pathlib import Path

import pytest

from app import keys
from app import settings
from app.adapters.database import ImplementsDatabase
from app.adapters.database import SqliteDatabase
from app.adapters.postgres import PostgresDatabase
from app.commands import _common
from app.commands import import_legacy
from app.models import DigestStyle
from tests.fakes import stores
from tests.instrumentation import logs
from tests.web.site import ANN
from tests.web.site import CONSENT
from tests.web.site import CONSENT_VERSION
from tests.web.site import ORIGIN
from tests.web.site import Site

_MIGRATIONS = Path(__file__).resolve().parent.parent / "fakes" / "version_3"
_AT = "2026-11-01T08:00:00.000000Z"
_OWNER = "owner@example.net"
_PROFILE: dict[str, object] = {
    "email": _OWNER,
    "timezone": "Asia/Shanghai",
    "delivery_hour": 7,
    "digest_style": "brief",
}
_INTERESTS: dict[str, object] = {
    "topics": ["inference"],
    "keywords_include": ["vLLM", " vLLM ", ""],
    "keywords_exclude": ["crypto"],
    "followed_authors": ["Someone"],
    "preferred_sources": ["alpha", "x-home"],
    "blocked_sources": ["beta"],
    "technical_depth": "high-level",
    "topic_weights": {"inference": 1.5, "no-such-topic": 2.0},
}
# Id, whether it is on, weight and mode.
_SOURCES = (
    ("alpha", 1, 0.5, None),
    ("beta", 0, 1.0, None),
    ("same", 1, 1.0, None),
    ("elsewhere", 1, 0.4, None),
    ("x-home", 1, 0.3, "home"),
    ("xiaohongshu-following", 0, 1.0, "following"),
)


def _file(
    path: Path,
    *,
    profile: dict[str, object] | None = None,
    interests: dict[str, object] | None = None,
) -> Path:
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )

        for script in sorted(_MIGRATIONS.glob("*.sql")):
            connection.executescript(script.read_text(encoding="utf-8"))

            connection.execute(
                "INSERT INTO schema_migrations VALUES (?, ?)", (script.name, _AT)
            )

        for source, enabled, weight, mode in _SOURCES:
            config = {"kind": "rss", "url": "https://user:hunter2-token@example.net/f"}

            connection.execute(
                "INSERT INTO sources (id, name, kind, category, language, enabled, "
                "weight, config_json, created_at, updated_at) "
                "VALUES (?, ?, 'rss', 'media', 'en', ?, ?, ?, ?, ?)",
                (
                    source,
                    source,
                    enabled,
                    weight,
                    json.dumps(config | ({} if mode is None else {"mode": mode})),
                    _AT,
                    _AT,
                ),
            )

        for key, value in (("profile", profile), ("interests", interests)):
            if value is not None:
                connection.execute(
                    "INSERT INTO preferences (key, value_json, updated_at) "
                    "VALUES (?, ?, ?)",
                    (key, json.dumps(value), _AT),
                )

        connection.commit()

    return path


@pytest.fixture
def old(tmp_path: Path) -> Path:
    return _file(tmp_path / "old.sqlite3", profile=_PROFILE, interests=_INTERESTS)


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def unmigrated(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[ImplementsDatabase]:
    """Closed by the command that opens it."""

    if request.param == "sqlite":
        yield SqliteDatabase(str(tmp_path / "empty.sqlite3"))

        return

    server = request.getfixturevalue("postgres_server")
    name = stores.new_name()
    asyncio.run(stores.create(server, name, options="TEMPLATE template0"))

    yield PostgresDatabase(stores.address_of(server, name))

    asyncio.run(stores.drop(server, name))


async def _add_sources(site: Site) -> None:
    for source in ("alpha", "beta", "same", "x-home", "xiaohongshu-following"):
        await site.add_source(source, source)


def _state(path: Path) -> tuple[bytes, list[str]]:
    """The content of the file, and what lies beside it."""

    return path.read_bytes(), sorted(entry.name for entry in path.parent.iterdir())


async def _counts(site: Site) -> list[object]:
    return [
        await site.value(f"SELECT COUNT(*) FROM {table}")
        for table in ("users", "outbox", "consents", "login_tokens", "audit_log")
    ]


async def _execute(site: Site, path: Path, *, email: str) -> int:
    return await import_legacy.execute(site.operator(site.ctx.keys), path, email=email)


class TestImport:
    async def test_the_owner_becomes_a_pending_user_with_the_same_choices(
        self, site: Site, old: Path
    ) -> None:
        await _add_sources(site)
        before = _state(old)

        assert await _execute(site, old, email=" Ann@Example.org ") == 0

        user = await site.store.fetch_one("SELECT * FROM users")
        assert user is not None
        interests = json.loads(str(user["interests_json"]))

        assert (
            user["email"],
            user["status"],
            user["timezone"],
            user["delivery_hour"],
            user["digest_style"],
        ) == (ANN, "pending", "Asia/Shanghai", 7, DigestStyle.DEEP)

        assert interests["keywords_include"] == ["vLLM"]
        assert interests["keywords_exclude"] == ["crypto"]
        assert interests["blocked_sources"] == ["beta"]
        assert "followed_authors" not in interests
        assert interests["topic_weights"] == {"inference": 1.5}

        chosen = await site.store.fetch_all(
            "SELECT source_id, weight, muted FROM user_sources ORDER BY source_id"
        )

        assert [(r["source_id"], r["muted"]) for r in chosen] == [
            ("alpha", 0),
            ("beta", 1),
        ]

        assert chosen[0]["weight"] == 0.5
        assert _state(old) == before

    async def test_with_an_identity_provider_no_mail_is_sent(
        self,
        site: Site,
        old: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(settings, "OIDC_ISSUER", "https://login.example.org")

        assert await _execute(site, old, email=ANN) == 0

        assert await site.value("SELECT status FROM users") == "pending"
        assert await site.value("SELECT count(*) FROM outbox") == 0
        assert await site.value("SELECT count(*) FROM login_tokens") == 0
        assert "No mail is sent" in capsys.readouterr().out

    async def test_nothing_private_of_the_old_service_is_copied(
        self, site: Site, old: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await _add_sources(site)
        assert await _execute(site, old, email=ANN) == 0

        stored = str(
            [
                [
                    dict(row)
                    for row in await site.store.fetch_all(f"SELECT * FROM {name}")
                ]
                for name in ("users", "user_sources", "outbox", "audit_log", "consents")
            ]
        )

        for private in (_OWNER, "hunter2", "x-home", "xiaohongshu", "elsewhere"):
            assert private not in stored

        assert await site.value("SELECT COUNT(*) FROM deliveries") == 0
        assert ANN not in capsys.readouterr().out
        assert ANN not in str(await site.value("SELECT detail_json FROM audit_log"))

    async def test_the_link_in_the_mail_confirms_in_a_browser_that_asked_for_nothing(
        self, site: Site, old: Path
    ) -> None:
        await _execute(site, old, email=ANN)
        assert await site.value("SELECT count(*) FROM consents") == 0
        browser = site.browser()
        link = await site.mail(ANN)
        opened = unescape((await browser.get(link)).text)

        unread = await browser.post(
            "/confirm", data={"token": link.partition("token=")[2]}, headers=ORIGIN
        )

        assert CONSENT in opened
        assert ">Subscribe</button>" in opened
        assert CONSENT in unescape(unread.text)
        assert await site.value("SELECT status FROM users") == "pending"

        entered = await site.follow(browser, link)

        assert await site.value("SELECT text_version FROM consents") == (
            CONSENT_VERSION
        )

        assert entered.headers["location"] == "/preferences"
        assert await site.value("SELECT status FROM users") == "active"
        assert (await browser.get("/preferences")).status_code == 200

    async def test_after_the_link_has_expired_a_sign_up_keeps_the_choices(
        self, site: Site, old: Path
    ) -> None:
        await _execute(site, old, email=ANN)
        await site.expire("login_tokens")
        assert (await site.member(ANN)) is not None

        assert await site.value("SELECT timezone FROM users") == "Asia/Shanghai"
        assert await site.value("SELECT status FROM users") == "active"

    @pytest.mark.parametrize(
        ("profile", "interests"),
        [
            (None, None),
            (
                {"timezone": "Mars/Base", "delivery_hour": 24, "digest_style": "loud"},
                {"topics": "inference", "topic_weights": [1], "technical_depth": 3},
            ),
            (
                {"timezone": None, "delivery_hour": True},
                {"topics": [None, 5, "a\nb"], "topic_weights": {"inference": "1"}},
            ),
        ],
    )
    async def test_what_version_4_does_not_know_becomes_the_default(
        self,
        profile: dict[str, object] | None,
        interests: dict[str, object] | None,
        site: Site,
        tmp_path: Path,
    ) -> None:
        path = _file(tmp_path / "v3", profile=profile, interests=interests)

        assert await _execute(site, path, email=ANN) == 0

        user = await site.store.fetch_one("SELECT * FROM users")
        assert user is not None
        stored = json.loads(str(user["interests_json"]))

        assert user["digest_style"] == "deep"
        assert user["timezone"] != "Mars/Base"
        assert 0 <= int(str(user["delivery_hour"])) <= 23
        assert (stored["topics"], stored["topic_weights"]) == ([], {})


class TestRefusal:
    async def _refused(self, site: Site, path: Path, email: str = ANN) -> None:
        before = await _counts(site)

        assert await _execute(site, path, email=email) == 1

        assert await _counts(site) == before

    @pytest.mark.parametrize("content", [None, b"", b"not a database" * 100])
    async def test_a_file_that_is_no_database(
        self, content: bytes | None, site: Site, tmp_path: Path
    ) -> None:
        path = tmp_path / "other"

        if content is not None:
            path.write_bytes(content)

        await self._refused(site, path)

    @pytest.mark.parametrize("migration", [None, "0001_baseline.sql"])
    async def test_a_database_of_something_else(
        self, migration: str | None, site: Site, tmp_path: Path
    ) -> None:
        path = tmp_path / "other"

        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE preferences (key TEXT, value_json TEXT)")

            if migration is not None:
                connection.execute("CREATE TABLE sources (id TEXT)")
                connection.execute("CREATE TABLE schema_migrations (name TEXT)")

                connection.execute(
                    "INSERT INTO schema_migrations VALUES (?)", (migration,)
                )

            connection.commit()

        await self._refused(site, path)

    async def test_an_address_that_has_an_account(self, site: Site, old: Path) -> None:
        await site.member(ANN)

        await self._refused(site, old, "ANN@example.org")

    async def test_an_address_that_must_get_no_mail(
        self, site: Site, old: Path
    ) -> None:
        mac = keys.macs(site.ctx.keys.email, ANN)[0]

        await site.store.execute(
            "INSERT INTO suppressions (email_hmac, reason, created_at) "
            "VALUES (?, 'complaint', app_now())",
            (mac,),
        )

        await self._refused(site, old)

    async def test_an_address_that_is_none(self, site: Site, old: Path) -> None:
        await self._refused(site, old, "ann")

    async def test_a_failure_of_the_database_is_told_without_the_address(
        self,
        old: Path,
        unmigrated: ImplementsDatabase,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The database of the service was never migrated."""

        monkeypatch.setattr(_common, "open_database", lambda: unmigrated)

        code = await import_legacy.run(argparse.Namespace(database=old, email=ANN))

        failed = logs.interface_record(caplog, "Import failed.")
        assert code == 1
        assert ANN not in capsys.readouterr().out + str(failed)
