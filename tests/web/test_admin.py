import json
from pathlib import Path

import pytest

from app import cli
from app import keys
from app import settings
from app.adapters import http
from app.commands import _common
from app.commands import admin
from app.keys import Keyrings
from app.repositories.audit_log import AuditLogRepository
from app.repositories.identities import Identity
from app.repositories.suppressions import SuppressionReason
from tests.fakes import rows
from tests.fakes.database import FaultyDatabase
from tests.fakes.database import InjectedFault
from tests.instrumentation import logs
from tests.web import test_webhook
from tests.web.site import ANN
from tests.web.site import BOB
from tests.web.site import Site

_NO_KEYS = Keyrings()
_SECRET = test_webhook._secret(test_webhook._KEY)


async def _run(site: Site, line: str, *, keyrings: Keyrings = _NO_KEYS) -> int:
    """The command as the operator types it. The process has a database address and,
    but for `unsuppress`, needs no keys."""

    arguments = cli._build_parser().parse_args(
        ["admin", *line.split(), *([] if line == "status" else ["--actor", "ops"])]
    )

    return await admin.execute(site.operator(keyrings), arguments)


async def _audit(site: Site) -> list[tuple[object, ...]]:
    rows = await site.store.fetch_all(
        "SELECT actor, action, target FROM audit_log WHERE actor <> 'user' "
        "ORDER BY created_at, id"
    )

    return [tuple(row.values()) for row in rows]


class TestFlags:
    async def test_pause_and_resume(self, site: Site) -> None:
        assert await _run(site, "pause delivery_paused") == 0
        paused = await site.value("SELECT value FROM system_flags")
        assert await _run(site, "resume delivery_paused") == 0

        assert paused == 1
        assert await site.value("SELECT value FROM system_flags") == 0

        assert await _audit(site) == [
            ("ops", "flag.pause", "delivery_paused"),
            ("ops", "flag.resume", "delivery_paused"),
        ]


async def test_the_status_shows_a_time_that_cannot_be_read(
    site: Site, capsys: pytest.CaptureFixture[str]
) -> None:
    """PostgreSQL knows years that Python does not, and the operator needs the command
    most when something is wrong."""

    await site.store.execute(
        "INSERT INTO editions (id, run_id, state, created_at, published_at, "
        "released_at, entry_count) VALUES "
        "('far', 'run', 'published', app_now(), app_now(), "
        "'10266-01-01T00:00:00.000000Z', 1)"
    )

    assert await _run(site, "status") == 0
    assert "10266-01-01T00:00:00.000000Z (cannot be read)" in capsys.readouterr().out


class TestUsers:
    async def test_a_suspension_ends_sessions_mail_and_login(self, site: Site) -> None:
        browser = await site.member()
        user_id = await site.user_id()
        await site.add_delivery(user_id, state="queued")

        assert await _run(site, f"user suspend {ANN}") == 0

        await site.ask(site.browser(), "/login", ANN)
        assert (await browser.get("/api/me")).status_code == 401
        assert await site.value("SELECT status FROM users") == "suspended"
        assert await site.value("SELECT state FROM deliveries") == "cancelled"
        assert await site.value("SELECT count(*) FROM outbox") == 1
        assert await _audit(site) == [("ops", "user.suspend", user_id)]

    async def test_a_suspension_undone_lets_the_user_in_and_sends_nothing_before(
        self, site: Site
    ) -> None:
        await site.member()
        user_id = await site.user_id()
        await _run(site, f"user suspend {ANN}")

        assert await _run(site, f"user unsuspend {ANN}") == 0

        browser = site.browser(peer="192.0.2.44")
        await site.ask(browser, "/login", ANN)
        await site.follow(browser, await site.mail(ANN))

        # A login is no consent.
        assert await site.value("SELECT status FROM users") == "unsubscribed"
        assert await site.value("SELECT count(*) FROM consents") == 1

        await site.member()

        assert await site.value("SELECT status FROM users") == "active"
        assert await site.value("SELECT count(*) FROM consents") == 2

        assert await _audit(site) == [
            ("ops", "user.suspend", user_id),
            ("ops", "user.unsuspend", user_id),
        ]

    async def test_an_account_can_be_given_to_a_new_identity(self, site: Site) -> None:
        browser = await site.member()
        user_id = await site.user_id()
        identity = Identity(issuer="https://login.example.org", subject="ann-1")
        await site.ctx.identities.add(identity, user_id=user_id)

        assert await _run(site, f"user unlink {ANN}") == 0
        assert await _run(site, f"user unlink {ANN}") == 1

        assert await site.ctx.identities.find_user(identity) is None
        assert (await browser.get("/api/me")).status_code == 401
        assert await _audit(site) == [("ops", "user.unlink", user_id)]

    async def test_only_a_suspension_can_be_undone(self, site: Site) -> None:
        await site.member()

        assert await _run(site, f"user unsuspend {ANN}") == 1
        assert await site.value("SELECT status FROM users") == "active"
        assert await _audit(site) == []

    async def test_a_suppression_is_lifted_whichever_key_it_was_made_with(
        self, site: Site
    ) -> None:
        await site.member()
        user_id = await site.user_id()

        for key in site.ctx.keys.email:
            await site.ctx.suppressions.add(
                keys.mac(key, ANN), SuppressionReason.HARD_BOUNCE
            )

        await site.ctx.suppressions.add("another", SuppressionReason.COMPLAINT)

        found = await _run(site, f"user unsuppress {ANN}", keyrings=site.ctx.keys)
        again = await _run(site, f"user unsuppress {ANN}", keyrings=site.ctx.keys)

        assert (found, again) == (0, 1)
        assert await site.value("SELECT count(*) FROM suppressions") == 1
        assert await _audit(site) == [("ops", "user.unsuppress", user_id)]

    async def test_a_suppression_is_lifted_when_the_account_is_gone(
        self, site: Site
    ) -> None:
        mac = keys.mac(site.ctx.keys.email[0], ANN)
        await site.ctx.suppressions.add(mac, SuppressionReason.COMPLAINT)

        found = await _run(site, f"user unsuppress {ANN}", keyrings=site.ctx.keys)

        assert found == 0
        assert await _audit(site) == [("ops", "user.unsuppress", None)]

    @pytest.mark.parametrize(
        ("address", "text"), [(ANN, "EMAIL_HMAC_KEYS"), ("ann", "not an address")]
    )
    async def test_a_suppression_that_cannot_be_looked_up_is_a_failure(
        self, site: Site, capsys: pytest.CaptureFixture[str], address: str, text: str
    ) -> None:
        assert await _run(site, f"user unsuppress {address}") == 1
        assert text in capsys.readouterr().out

    async def test_lifting_a_suppression_says_that_the_reader_has_to_sign_up_again(
        self,
        site: Site,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(settings, "RESEND_WEBHOOK_SECRETS", (_SECRET,))
        await site.member()
        user_id = await site.user_id()
        await test_webhook._send(site, test_webhook._event(**test_webhook._HARD))

        await _run(site, f"user unsuppress {ANN}", keyrings=site.ctx.keys)

        said = capsys.readouterr().out
        assert await site.value("SELECT status FROM users") == "unsubscribed"
        assert f"user {user_id} stays unsubscribed" in said
        assert "sign up again" in said
        assert "the provider has a list of its own" in said

        await site.member()

        assert await site.value("SELECT status FROM users") == "active"

    @pytest.mark.parametrize(
        ("status", "said"),
        [
            ("active", "still subscribed and gets the next digest"),
            ("pending", "has not confirmed"),
            ("suspended", "is suspended and gets nothing"),
        ],
    )
    async def test_lifting_a_suppression_names_what_else_stands_in_the_way(
        self,
        site: Site,
        status: str,
        said: str,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        await site.member()
        await site.store.execute("UPDATE users SET status = ?", (status,))
        mac = keys.mac(site.ctx.keys.email[0], ANN)
        await site.ctx.suppressions.add(mac, SuppressionReason.SOFT_BOUNCE)

        await _run(site, f"user unsuppress {ANN}", keyrings=site.ctx.keys)

        assert said in capsys.readouterr().out

    @pytest.mark.parametrize(
        "action", ["suspend", "unsuspend", "canary", "delete", "status"]
    )
    async def test_a_deleted_account_is_a_failure_and_no_success(
        self, site: Site, action: str
    ) -> None:
        await site.member()
        user_id = await site.user_id()
        await _run(site, f"user delete {user_id}")

        assert await _run(site, f"user {action} {user_id}") == 1
        assert await site.value("SELECT status FROM users") == "deleted"
        assert await _audit(site) == [("ops", "user.delete", user_id)]

    async def test_the_status_of_a_reader_names_the_reason_and_no_address(
        self, site: Site, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await site.member()
        user_id = await site.user_id()
        await site.add_delivery(user_id, state="failed", message_id="m-1")
        await site.store.execute("UPDATE deliveries SET error = 'render_failed'")

        assert await _run(site, f"user status {ANN}") == 0

        said = capsys.readouterr().out
        assert f"Reader {user_id}: active" in said
        assert "2026-12-24  failed (render_failed)" in said
        assert ANN not in said
        assert await _audit(site) == [("ops", "user.status", user_id)]

    async def test_a_canary_is_switched_on_and_off(self, site: Site) -> None:
        await site.member()

        await _run(site, f"user canary {ANN}")
        on = await site.value("SELECT canary FROM users")
        await _run(site, f"user canary {ANN} --off")

        assert (on, await site.value("SELECT canary FROM users")) == (1, 0)

    async def test_an_export_is_the_one_the_user_gets(
        self, site: Site, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await site.member()

        assert await _run(site, f"user export {ANN}") == 0

        assert json.loads(capsys.readouterr().out)["users"][0]["email"] == ANN

    async def test_a_deletion_is_audited_by_id(self, site: Site) -> None:
        await site.member()
        user_id = await site.user_id()

        assert await _run(site, f"user delete {ANN}") == 0

        assert await site.value("SELECT status FROM users") == "deleted"
        assert await _audit(site) == [("ops", "user.delete", user_id)]

    async def test_an_unknown_address_is_a_failure(
        self, site: Site, capsys: pytest.CaptureFixture[str]
    ) -> None:
        for action in ("suspend", "unsuspend", "canary", "delete", "export"):
            assert await _run(site, f"user {action} {ANN}") == 1

        assert ANN not in capsys.readouterr().out
        assert await _audit(site) == []


class TestFailure:
    async def test_an_unexpected_error_is_logged_without_its_text(
        self,
        site: Site,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        faulty = FaultyDatabase(site.store)
        faulty.fail_at(1)
        monkeypatch.setattr(_common, "open_database", lambda: faulty)

        arguments = cli._build_parser().parse_args(
            ["admin", "pause", "delivery_paused", "--actor", "ops"]
        )

        assert await admin.run(arguments) == 1

        record = logs.interface_record(caplog, "Operator command failed.")
        assert record["error"] == "InjectedFault"
        assert "write 1 failed" not in capsys.readouterr().out


class TestStatus:
    async def test_a_new_installation_has_one(
        self, site: Site, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert await _run(site, "status") == 0

        said = capsys.readouterr().out
        assert "schema: 2" in said
        assert "delivery_paused: clear" in said
        assert "Newest editions\n  none" in said
        assert "commits: confirmed" in said

    async def test_it_shows_what_is_wrong_and_names_no_reader(
        self, site: Site, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await site.member()
        user_id = await site.user_id()
        now = await site.store.now()
        await site.add_delivery(user_id, date=now.date().isoformat(), state="failed")
        await site.store.execute("UPDATE deliveries SET error = 'lost_claims'")
        await site.add_edition("e-1", event_id="v-1")
        await _run(site, "pause delivery_paused")

        for source, fails_at_last in (("alpha", True), ("beta", False)):
            await site.add_source(source, source)

            for number, ok in enumerate((fails_at_last, not fails_at_last)):
                await site.store.execute(
                    "INSERT INTO source_runs (source_id, started_at, finished_at, ok, "
                    "error) VALUES (?, app_now_plus(?), app_now(), ?, 'http_error')",
                    (source, number - 10, int(ok)),
                )

        await site.store.execute(
            "INSERT INTO send_batches (id, state, available_at, created_at) "
            "VALUES ('b-1', 'pending', app_now(), app_now())"
        )

        before = await site.dump()
        capsys.readouterr()

        assert await _run(site, "status") == 0

        said = capsys.readouterr().out
        assert "delivery_paused: SET, by ops at" in said
        assert "e-1  published, 1 entries" in said
        assert "failed: 1 (lost_claims)" in said
        assert "alpha: http_error" in said
        assert "beta" not in said
        assert "pending: 1, the oldest from" in said
        assert "queued: 1" in said
        assert user_id not in said
        assert ANN not in said
        assert await site.dump() == before


class TestRepairs:
    async def test_the_failed_digests_of_a_day_are_queued_again(
        self, site: Site, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await site.member()
        user_id = await site.user_id()
        await site.add_delivery(user_id, date="2026-12-24", state="failed")
        await site.add_delivery(user_id, date="2026-12-25", state="failed")

        assert await _run(site, "digests requeue --date 2026-12-24") == 0

        assert "1 failed digest(s)" in capsys.readouterr().out

        assert await site.store.fetch_all(
            "SELECT local_date, state FROM deliveries ORDER BY local_date"
        ) == [
            {"local_date": "2026-12-24", "state": "queued"},
            {"local_date": "2026-12-25", "state": "failed"},
        ]

        assert await _audit(site) == [("ops", "digests.requeue", "2026-12-24")]

    async def test_the_suppressions_of_a_period_and_reason_are_lifted(
        self, site: Site, capsys: pytest.CaptureFixture[str]
    ) -> None:
        for mac, reason, at in (
            ("in", "hard_bounce", "2026-12-24T08:30:00.000000Z"),
            ("later", "hard_bounce", "2026-12-24T09:00:00.000000Z"),
            ("other", "complaint", "2026-12-24T08:30:00.000000Z"),
        ):
            await site.store.execute(
                "INSERT INTO suppressions (email_hmac, reason, created_at) "
                "VALUES (?, ?, ?)",
                (mac, reason, at),
            )

        period = "--since 2026-12-24T08:00 --until 2026-12-24T10:00+01:00"

        command = f"suppressions lift --reason hard_bounce {period}"
        assert await _run(site, command) == 1
        assert "EMAIL_HMAC_KEYS" in capsys.readouterr().out

        assert await _run(site, command, keyrings=site.ctx.keys) == 0

        said = capsys.readouterr().out
        assert "1 address(es) may get mail again, and 0 reader(s)" in said

        assert await site.store.fetch_all(
            "SELECT email_hmac FROM suppressions ORDER BY email_hmac"
        ) == [{"email_hmac": "later"}, {"email_hmac": "other"}]

        assert await _audit(site) == [("ops", "suppressions.lift", None)]


class TestLeavers:
    async def test_a_list_of_addresses_and_ids_is_deleted(
        self, site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await site.member(ANN)
        await site.member(BOB)
        await site.member("cy@example.org")
        bob = await site.user_id(BOB)
        leavers = tmp_path / "leavers.txt"

        leavers.write_text(
            f"\ufeffAnn@Example.org\r\n\n{bob}\nnobody@example.org\nno-such-id\n",
            encoding="utf-8",
        )

        assert await _run(site, f"users deprovision --file {leavers}") == 0

        assert capsys.readouterr().out == (
            "deleted 2 of 4 account(s)\nno account for line(s): 4, 5\n"
        )

        rows = await site.store.fetch_all("SELECT email FROM users WHERE email <> ''")
        assert rows == [{"email": "cy@example.org"}]

    async def test_a_missing_file_is_a_failure(self, site: Site) -> None:
        assert await _run(site, "users deprovision --file /no/such/file") == 1

    async def test_after_a_restore_the_deletions_are_repeated_from_the_list(
        self, site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await site.member()
        await site.member(BOB)
        user_id = await site.user_id()
        await _run(site, f"user delete {ANN}")
        capsys.readouterr()

        assert await _run(site, "users deleted --since 2026-01-01") == 0

        saved = tmp_path / "deleted.txt"
        saved.write_text(capsys.readouterr().out, encoding="utf-8")

        # What the backup brings back.
        await site.store.execute(
            "UPDATE users SET status = 'active', email = ?, deleted_at = NULL "
            "WHERE id = ?",
            (ANN, user_id),
        )

        assert await _run(site, f"users deprovision --file {saved}") == 0
        assert saved.read_text(encoding="utf-8") == f"{user_id}\n"

        assert (
            await site.value("SELECT status FROM users WHERE id = ?", user_id)
            == "deleted"
        )

    async def test_the_list_starts_at_the_day_given(
        self, site: Site, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await site.member()
        await _run(site, f"user delete {ANN}")
        capsys.readouterr()

        await _run(site, "users deleted --since 2999-01-01")

        assert capsys.readouterr().out == ""


class TestSources:
    _RSS = (
        "source add beta --name Beta --category media --language en "
        '--config {"kind":"rss","url":"https://beta.example.org/feed"}'
    )

    @pytest.fixture(autouse=True)
    def public(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def is_public(url: str) -> bool:
            return "example.org" in url

        monkeypatch.setattr(http, "is_public_url", is_public)

    async def test_a_source_that_rests_is_read_again_by_an_operator(
        self, site: Site, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert await _run(site, "source retry beta") == 1
        await _run(site, self._RSS)
        assert await _run(site, "source retry beta") == 1
        assert "switched off" in capsys.readouterr().out
        await _run(site, "source enable beta")

        assert await _run(site, "source retry beta") == 0

        assert await site.value("SELECT forgiven_at FROM sources") is not None

        actions = await site.store.fetch_all("SELECT action, target FROM audit_log")
        retried = {"action": "source.retry", "target": "beta"}
        assert actions.count(retried) == 1

    async def test_a_new_source_is_off_until_it_is_enabled(self, site: Site) -> None:
        assert await _run(site, f"{self._RSS} --terms-reference T-1") == 0

        added = await site.store.fetch_one(
            "SELECT enabled, terms_reference FROM sources"
        )

        assert await _run(site, "source enable beta") == 0
        enabled = await site.value("SELECT enabled FROM sources")
        assert await _run(site, "source disable beta") == 0

        assert added == {"enabled": 0, "terms_reference": "T-1"}
        assert (enabled, await site.value("SELECT enabled FROM sources")) == (1, 0)

        assert [entry[1:] for entry in await _audit(site)] == [
            ("source.add", "beta"),
            ("source.enable", "beta"),
            ("source.disable", "beta"),
        ]

    @pytest.mark.parametrize(
        "config",
        [
            '{"kind":"rss","url":"http://10.0.0.1/feed"}',
            '{"kind":"x","mode":"home"}',
            '{"kind":"xiaohongshu","mode":"following"}',
            '{"kind":"unknown"}',
            "[]",
            "not-json",
        ],
    )
    async def test_a_source_that_must_not_be_read_is_refused(
        self, site: Site, config: str
    ) -> None:
        line = self._RSS.partition(" --config ")[0]

        assert await _run(site, f"{line} --config {config}") == 1
        assert await site.value("SELECT count(*) FROM sources") == 0

    async def test_an_id_is_taken_once_and_an_unknown_one_is_a_failure(
        self, site: Site
    ) -> None:
        await _run(site, self._RSS)

        assert await _run(site, self._RSS) == 1
        assert await _run(site, "source enable missing") == 1
        assert len(await _audit(site)) == 1


class TestRules:
    async def test_the_minimum_hold_is_set_and_audited(
        self, site: Site, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert await _run(site, "editions min-hold --minutes 60") == 0
        assert "wait 60 minutes or longer" in capsys.readouterr().out
        assert await site.value("SELECT min_hold_seconds FROM edition_rules") == 3600

        assert await site.store.fetch_all(
            "SELECT actor, action, detail_json FROM audit_log"
        ) == [
            {
                "actor": "ops",
                "action": "editions.min-hold",
                "detail_json": '{"minutes":60,"before":10}',
            }
        ]

    @pytest.mark.parametrize("minutes", [-1, 1441])
    async def test_a_hold_out_of_range_changes_nothing(
        self, site: Site, minutes: int
    ) -> None:
        assert await _run(site, f"editions min-hold --minutes={minutes}") == 1
        assert await site.value("SELECT min_hold_seconds FROM edition_rules") == 600
        assert await _audit(site) == []


class TestEditions:
    async def _states(self, site: Site) -> tuple[object, object]:
        return (
            await site.value("SELECT state FROM editions"),
            await site.value("SELECT unpublished FROM edition_entries"),
        )

    async def test_an_edition_that_is_not_there_is_reported(
        self, site: Site, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert await _run(site, "edition hold e1") == 1
        assert "edition e1: not_found" in capsys.readouterr().out
        assert await _audit(site) == []

    async def test_each_change_is_audited_and_a_refusal_is_not(
        self, site: Site
    ) -> None:
        await site.add_story("v1")
        await site.add_edition("e1", event_id="v1")

        assert await _run(site, "edition hold e1") == 0
        assert await _run(site, "edition hold e1") == 1
        assert await _run(site, "edition release e1") == 0
        assert await _run(site, "event unpublish v1") == 0
        assert await _run(site, "event unpublish v9") == 1
        assert await self._states(site) == ("published", 1)
        assert await _run(site, "event republish v1") == 0
        assert await _run(site, "event republish v1") == 1
        assert await _run(site, "edition revoke e1") == 0

        assert await self._states(site) == ("revoked", 0)

        assert await _audit(site) == [
            ("ops", "edition.hold", "e1"),
            ("ops", "edition.release", "e1"),
            ("ops", "event.unpublish", "v1"),
            ("ops", "event.republish", "v1"),
            ("ops", "edition.revoke", "e1"),
        ]

    async def test_republishing_names_what_still_keeps_the_story_out(
        self, site: Site, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await rows.add(site.store, "sources", id="alpha")

        for name in ("v1", "v2"):
            await site.add_story(name)
            await rows.add(site.store, "items", id=f"item-{name}", event_id=name)

        await site.add_edition("e1", event_id="v1")

        await site.store.execute(
            "UPDATE edition_entries SET item_ids_json = ?", ('["item-v1", "item-v2"]',)
        )

        await _run(site, "event unpublish v1")
        await _run(site, "event unpublish v2")
        capsys.readouterr()

        assert await _run(site, "event republish v1") == 0
        assert capsys.readouterr().out.strip().endswith("republished too: v2")
        assert await _run(site, "event republish v2") == 0
        assert "stays out" not in capsys.readouterr().out

    @pytest.mark.parametrize("line", ["edition revoke e1", "event unpublish v1"])
    async def test_a_change_whose_entry_cannot_be_written_does_not_happen(
        self, site: Site, monkeypatch: pytest.MonkeyPatch, line: str
    ) -> None:
        await site.add_story("v1")
        await site.add_edition("e1", event_id="v1")

        async def refuse(*_: object, **__: object) -> None:
            raise InjectedFault("no entry")

        monkeypatch.setattr(AuditLogRepository, "add", refuse)

        with pytest.raises(InjectedFault):
            await _run(site, line)

        assert await self._states(site) == ("published", 0)
