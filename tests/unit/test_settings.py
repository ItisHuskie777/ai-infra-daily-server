"""The settings are read at import, so each case loads a private copy of the module
under an environment of its own; the module the service uses is not touched."""

import importlib.util
import os
import re
import sys
from collections.abc import Mapping
from ipaddress import ip_network
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pytest

from app import settings

ROOT = Path(__file__).resolve().parents[2]
COMMON = {"DATABASE_URL": "postgresql://aid@db.example/aid"}
_VERIFIED = "postgresql://aid@db.example/aid?sslmode=verify-full"
KEYS = {
    "SECRET_KEYS": "test-link-key-0123456789",
    "EMAIL_HMAC_KEYS": "test-email-key-0123456789",
}
SERVE = {
    **COMMON,
    **KEYS,
    "RESEND_WEBHOOK_SECRETS": "test-webhook-0123456789",
    "PUBLIC_BASE_URL": "https://digest.example.org",
    "SIGNUP_ALLOWED_DOMAINS": "example.org",
    "SUPPORT_EMAIL": "support@example.org",
    "PRIVACY_URL": "https://example.org/privacy",
}
DELIVER = {
    **COMMON,
    **KEYS,
    "RESEND_API_KEY": "test-mail-key-0123456789",
    "EMAIL_FROM_DIGEST": "Digest <digest@news.example.org>",
    "EMAIL_FROM_TRANSACTIONAL": "Digest <account@mail.example.org>",
    "SUPPORT_EMAIL": "support@example.org",
    "PUBLIC_BASE_URL": "https://digest.example.org",
    "COMPANY_ADDRESS": "1 Example Street",
}
CONTENT = {
    **COMMON,
    "LLM_API_KEY": "test-model-key-0123456789",
    "LLM_BASE_URL": "https://llm.example.org",
    "LLM_MODEL": "test-model",
    "EMBEDDING_MODEL": "test-embedding",
}
ENVIRONMENTS: dict[settings.Command, dict[str, str]] = {
    "serve": SERVE,
    "deliver": DELIVER,
    "content": CONTENT,
    "maintain": COMMON,
    "migrate": COMMON,
    "admin": COMMON,
    "import-legacy": {
        **COMMON,
        "EMAIL_HMAC_KEYS": KEYS["EMAIL_HMAC_KEYS"],
        "PUBLIC_BASE_URL": SERVE["PUBLIC_BASE_URL"],
    },
}


def load(environment: Mapping[str, str]) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "settings_under_test", settings.__file__
    )

    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)

    with patch.dict(os.environ, environment, clear=True):
        spec.loader.exec_module(module)

    assert "settings_under_test" not in sys.modules

    return module


def problems(command: settings.Command, changes: Mapping[str, str]) -> tuple[str, ...]:
    found: tuple[str, ...] = load({**ENVIRONMENTS[command], **changes}).require(command)

    return found


class TestRequire:
    @pytest.mark.parametrize("command", sorted(ENVIRONMENTS))
    def test_a_command_starts_with_only_its_own_settings(
        self, command: settings.Command
    ) -> None:
        assert problems(command, {}) == ()

    @pytest.mark.parametrize("command", sorted(ENVIRONMENTS))
    def test_an_empty_environment_imports_and_every_required_name_is_reported(
        self, command: settings.Command
    ) -> None:
        found = load({}).require(command)

        assert found == tuple(
            f"{name} is not set" for name in settings.REQUIRED[command]
        )

    def test_no_command_needs_a_secret_of_another_process(self) -> None:
        def used(command: settings.Command) -> set[str]:
            return {*settings.REQUIRED[command], *settings.OPTIONAL[command]}

        assert not used("serve") & {"LLM_API_KEY", "RESEND_API_KEY"}

        assert not used("content") & {
            "SECRET_KEYS",
            "EMAIL_HMAC_KEYS",
            "OPERATOR_TOKENS",
            "RESEND_API_KEY",
            "RESEND_WEBHOOK_SECRETS",
        }

        assert "LLM_API_KEY" not in used("deliver")

    @pytest.mark.parametrize("command", sorted(ENVIRONMENTS))
    def test_the_settings_of_the_test_run_are_enough(
        self, command: settings.Command
    ) -> None:
        assert settings.require(command) == ()

    @pytest.mark.parametrize("value", ["ten", "1.5", "0", "1001", "9" * 5000, "٣"])
    def test_a_malformed_number_is_reported_and_the_default_is_used(
        self, value: str
    ) -> None:
        loaded = load({**COMMON, "DATABASE_POOL_MAX": value})

        assert loaded.DATABASE_POOL_MAX == 10

        assert loaded.require("admin") == (
            "DATABASE_POOL_MAX must be a whole number from 1 to 1000",
        )

        assert loaded.require("migrate") == ()

    @pytest.mark.parametrize("value", ["nan", "inf", "-0.1", "1.1", "half"])
    def test_a_malformed_ratio_is_reported(self, value: str) -> None:
        assert problems("content", {"EDITION_MAX_HEURISTIC_RATIO": value}) == (
            "EDITION_MAX_HEURISTIC_RATIO must be a number from 0 to 1",
        )

    def test_a_malformed_switch_and_log_level_are_reported(self) -> None:
        changes = {"TAKES_ENABLED": "yes", "LOG_LEVEL": "loud"}

        assert problems("content", changes) == (
            "LOG_LEVEL must be one of CRITICAL, DEBUG, ERROR, INFO, WARNING",
            "TAKES_ENABLED must be true or false",
        )

    def test_no_report_quotes_a_value(self) -> None:
        changes = {
            "SECRET_KEYS": "short-canary,short-canary",
            "DATABASE_URL": "mysql://aid:canary@db.example/aid",
            "PUBLIC_BASE_URL": "http://canary.example.org",
        }

        found = problems("serve", changes)

        assert len(found) == 4
        assert "canary" not in " ".join(found)


class TestCombinations:
    @pytest.mark.parametrize(
        ("command", "changes", "name"),
        [
            ("serve", {"SECRET_KEYS": "x" * 19}, "SECRET_KEYS"),
            ("serve", {"SECRET_KEYS": "x" * 64}, "SECRET_KEYS"),
            ("serve", {"OPERATOR_TOKENS": "tooshort"}, "OPERATOR_TOKENS"),
            ("serve", {"RESEND_WEBHOOK_SECRETS": "weak"}, "RESEND_WEBHOOK_SECRETS"),
            (
                "serve",
                {"EMAIL_HMAC_KEYS": KEYS["SECRET_KEYS"]},
                "SECRET_KEYS and EMAIL_HMAC_KEYS",
            ),
            (
                "serve",
                {
                    "OPERATOR_TOKENS": ",".join(
                        f"test-operator-{index}-0123456789" for index in range(3)
                    )
                },
                "OPERATOR_TOKENS",
            ),
            ("serve", {"PUBLIC_BASE_URL": "http://x.example.org"}, "PUBLIC_BASE_URL"),
            ("serve", {"PUBLIC_BASE_URL": "https://["}, "PUBLIC_BASE_URL"),
            ("serve", {"SIGNUP_ALLOWED_DOMAINS": "*,a.example"}, "SIGNUP_ALLOWED"),
            ("serve", {"SIGNUP_ALLOWED_DOMAINS": "*.example"}, "SIGNUP_ALLOWED"),
            ("serve", {"SIGNUP_ALLOWED_DOMAINS": "example"}, "SIGNUP_ALLOWED"),
            ("serve", {"DEFAULT_TIMEZONE": "Mars/Base"}, "DEFAULT_TIMEZONE"),
            ("serve", {"INTERNAL_PORT": "8000"}, "INTERNAL_PORT"),
            ("serve", {"TRUSTED_PROXIES": "10.0.0.1/8"}, "TRUSTED_PROXIES"),
            ("serve", {"DATABASE_POOL_MIN": "11"}, "DATABASE_POOL_MIN"),
            (
                "deliver",
                {"EMAIL_PROVIDER_BASE_URL": "http://api.example.org"},
                "EMAIL_PROVIDER_BASE_URL",
            ),
            ("deliver", {"EMAIL_FROM_DIGEST": "nobody"}, "EMAIL_FROM_DIGEST"),
            ("deliver", {"SUPPORT_EMAIL": "nobody"}, "SUPPORT_EMAIL"),
            (
                "deliver",
                {"EMAIL_FROM_TRANSACTIONAL": "other@NEWS.example.org"},
                "EMAIL_FROM_TRANSACTIONAL",
            ),
            ("deliver", {"MIN_DELIVERY_GAP_HOURS": "18"}, "MIN_DELIVERY_GAP_HOURS"),
            ("deliver", {"EDITION_DEFER_MINUTES": "360"}, "EDITION_DEFER_MINUTES"),
            (
                "deliver",
                {"EDITION_MAX_AGE_HOURS": "25"},
                "EDITION_FALLBACK_MAX_AGE_HOURS",
            ),
            ("content", {"LLM_BASE_URL": "http://llm.example.org"}, "LLM_BASE_URL"),
            ("content", {"X_COOKIE": "a=b"}, "COOKIE_SOURCES_APPROVED"),
            ("content", {"REDDIT_CLIENT_ID": "test"}, "REDDIT_CLIENT_ID"),
            ("content", {"LLM_STAGE_DEADLINE_MINUTES": "46"}, "LLM_STAGE_DEADLINE"),
            ("content", {"POOL_MAX_EVENTS": "99"}, "POOL_KEYWORD_SLOTS"),
            ("content", {"EDITION_MIN_ENTRIES": "601"}, "EDITION_MIN_ENTRIES"),
            ("migrate", {"DATABASE_URL": "sqlite:///aid"}, "DATABASE_URL"),
            ("migrate", {"DATABASE_URL": f"{_VERIFIED}"}, "DATABASE_URL"),
            (
                "migrate",
                {"DATABASE_URL": f"{_VERIFIED}&sslrootcert=system"},
                "DATABASE_URL",
            ),
            (
                "migrate",
                # A file, and no certificate in it.
                {"DATABASE_URL": f"{_VERIFIED}&sslrootcert={__file__}"},
                "DATABASE_URL",
            ),
            (
                "migrate",
                {"DATABASE_URL": "postgresql://aid:placeholder@db.example/aid"},
                "DATABASE_URL",
            ),
            ("deliver", {"RESEND_API_KEY": "placeholder"}, "RESEND_API_KEY"),
            ("deliver", {"DATABASE_REPLICATION": "yes"}, "DATABASE_REPLICATION"),
        ],
    )
    def test_a_refused_combination_is_one_line_naming_the_setting(
        self, command: settings.Command, changes: dict[str, str], name: str
    ) -> None:
        (found,) = problems(command, changes)

        assert found.startswith(name)

    @pytest.mark.parametrize(
        ("command", "changes"),
        [
            ("deliver", {"MIN_DELIVERY_GAP_HOURS": "17"}),
            ("deliver", {"EMAIL_PROVIDER_BASE_URL": "http://127.0.0.1:9100"}),
            ("serve", {"PUBLIC_BASE_URL": "http://localhost:8000/"}),
            ("serve", {"SIGNUP_ALLOWED_DOMAINS": "*"}),
            ("serve", {"SIGNUP_ALLOWED_DOMAINS": "A.example, b.example"}),
            ("content", {"X_COOKIE": "a=b", "COOKIE_SOURCES_APPROVED": "LEGAL-7"}),
        ],
    )
    def test_the_nearest_accepted_combination_starts(
        self, command: settings.Command, changes: dict[str, str]
    ) -> None:
        assert problems(command, changes) == ()


class TestValues:
    def test_lists_are_split_trimmed_and_kept_in_order(self) -> None:
        loaded = load(
            {
                "SECRET_KEYS": " b , ,a",
                "SIGNUP_ALLOWED_DOMAINS": "B.example,a.example",
                "TRUSTED_PROXIES": "10.0.0.0/8, 2001:db8::1",
            }
        )

        assert loaded.SECRET_KEYS == ("b", "a")
        assert loaded.SIGNUP_ALLOWED_DOMAINS == ("b.example", "a.example")

        assert (
            ip_network("10.0.0.0/8"),
            ip_network("2001:db8::1/128"),
        ) == loaded.TRUSTED_PROXIES

    def test_every_setting_is_in_the_example_file_and_used_by_a_command(
        self,
    ) -> None:
        source = Path(settings.__file__).read_text(encoding="utf-8")
        example = (ROOT / ".env.example").read_text(encoding="utf-8")

        read = set(
            re.findall(
                r"_(?:text|integer|decimal|switch|list|networks|replication)\(\s*\"([A-Z_0-9]+)\"",
                source,
            )
        )

        used = {
            name
            for table in (settings.REQUIRED, settings.OPTIONAL)
            for names in table.values()
            for name in names
        }

        assert len(read) > 60
        assert read == used

        assert {
            name
            for name in read
            if re.search(rf"^#?{name}=", example, re.MULTILINE) is None
        } == set()

    def test_the_defaults_in_the_example_file_are_the_defaults(self) -> None:
        example = (ROOT / ".env.example").read_text(encoding="utf-8")
        shown = dict(re.findall(r"^#([A-Z_]+)=(.+)$", example, re.MULTILINE))
        defaults = load({})
        written = load(shown)

        assert len(shown) > 40
        assert written._INVALID == {}

        assert {name: getattr(written, name) for name in shown} == {
            name: getattr(defaults, name) for name in shown
        }


_OIDC = {
    "OIDC_ISSUER": "https://login.example.org/realm/",
    "OIDC_CLIENT_ID": "digest",
    "OIDC_CLIENT_SECRET": "test-oidc-secret-0123456789",
}


class TestIdentityProvider:
    def test_it_is_off_by_default_and_on_with_three_settings(self) -> None:
        loaded = load({**SERVE, **_OIDC})

        assert not load(SERVE).uses_oidc()
        assert loaded.uses_oidc()
        assert loaded.require("serve") == ()
        # It is compared letter by letter.
        assert loaded.OIDC_ISSUER.endswith("/")

    def test_a_secret_that_waits_for_the_switch_is_no_mistake(self) -> None:
        secret = {"OIDC_CLIENT_SECRET": _OIDC["OIDC_CLIENT_SECRET"]}

        assert problems("serve", secret) == ()

    @pytest.mark.parametrize(
        ("changes", "problem"),
        [
            ({"OIDC_ISSUER": ""}, "OIDC_ISSUER must be set when OIDC_CLIENT_ID is"),
            ({"OIDC_CLIENT_ID": ""}, "OIDC_CLIENT_ID must be set when OIDC_ISSUER is"),
            (
                {"OIDC_CLIENT_SECRET": ""},
                "OIDC_CLIENT_SECRET must be set when OIDC_ISSUER is",
            ),
            (
                {"OIDC_ISSUER": "https://login.example.org/?tenant=1"},
                "OIDC_ISSUER must have no query, fragment or user name",
            ),
            (
                {"OIDC_ISSUER": "https://login.microsoftonline.com/Common/v2.0"},
                "OIDC_ISSUER must name one tenant by its id",
            ),
            (
                {"OIDC_CA_FILE": "/no/such/file"},
                "OIDC_CA_FILE is not a file with certificates",
            ),
            (
                {"OIDC_CA_FILE": __file__},
                "OIDC_CA_FILE is not a file with certificates",
            ),
            ({"OIDC_TRUST_EMAIL": "yes"}, "OIDC_TRUST_EMAIL must be true or false"),
        ],
        ids=str,
    )
    def test_a_mistake_is_found_before_the_start(
        self, changes: dict[str, str], problem: str
    ) -> None:
        assert problems("serve", {**_OIDC, **changes}) == (problem,)

    @pytest.mark.parametrize(
        "issuer", ["http://login.example.org", "login", "https://"]
    )
    def test_the_issuer_is_an_https_address(self, issuer: str) -> None:
        found = problems("serve", {**_OIDC, "OIDC_ISSUER": issuer})

        assert any(problem.startswith("OIDC_ISSUER must") for problem in found)

    def test_a_short_secret_is_refused(self) -> None:
        assert problems("serve", {**_OIDC, "OIDC_CLIENT_SECRET": "short"}) != ()
