"""The checks of an ID token, one attack each. The tokens are made by hand, so the
library under the checks is not asked to make what it should refuse."""

import json
from collections.abc import Mapping
from datetime import UTC
from datetime import datetime

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric import rsa

from app.adapters import id_token
from app.adapters.id_token import Claims
from app.adapters.id_token import IdTokenError
from app.result import OnSuccess
from app.result import is_error
from tests.fakes import identity_provider as fake

ISSUER = "https://login.example.org/realm"
CLIENT = "digest-client"
NONCE = "nonce-of-this-login"
NOW = datetime(2026, 12, 29, 12, tzinfo=UTC)
_SECONDS = int(NOW.timestamp())
RSA_KEY = rsa.generate_private_key(65_537, 2_048)
OTHER_KEY = rsa.generate_private_key(65_537, 2_048)
EC_KEY = ec.generate_private_key(ec.SECP256R1())
GOOD: Mapping[str, object] = {
    "iss": ISSUER,
    "aud": CLIENT,
    "sub": "ann-1",
    "exp": _SECONDS + 300,
    "iat": _SECONDS,
    "nonce": NONCE,
    "email": "ann@example.org",
}


def keys_of(*published: dict[str, object]) -> id_token.SigningKeys:
    keys = id_token.read_keys(json.dumps({"keys": published}).encode())
    assert keys is not None

    return keys


KEYS = keys_of(fake.published(RSA_KEY, "key-1"), fake.published(EC_KEY, "key-2"))


def verify(
    token: str,
    *,
    keys: id_token.SigningKeys = KEYS,
    issuer: str = ISSUER,
    nonce: str = NONCE,
) -> OnSuccess[Claims]:
    return id_token.verify(
        token, keys, issuer=issuer, client_id=CLIENT, nonce=nonce, now=NOW
    )


class TestSignature:
    @pytest.mark.parametrize("algorithm", ["RS256", "PS256"])
    def test_a_token_of_the_provider_is_accepted(self, algorithm: str) -> None:
        claims = verify(fake.signed(GOOD, RSA_KEY, algorithm=algorithm))

        assert not is_error(claims)
        assert (claims.issuer, claims.subject) == (ISSUER, "ann-1")

    def test_a_token_signed_with_a_curve_is_accepted(self) -> None:
        claims = verify(fake.signed(GOOD, EC_KEY, algorithm="ES256", key_id="key-2"))

        assert not is_error(claims)

    def test_header_fields_that_microsoft_adds_do_no_harm(self) -> None:
        assert not is_error(verify(fake.signed(GOOD, RSA_KEY, x5t="abc", nonce="x")))

    @pytest.mark.parametrize("algorithm", ["none", "None", "NONE", ""])
    def test_a_token_without_a_signature_is_refused(self, algorithm: str) -> None:
        content = fake.signed(GOOD, RSA_KEY, algorithm=algorithm).rpartition(".")[0]

        assert verify(f"{content}.") is IdTokenError.ALGORITHM

    def test_the_public_key_is_no_shared_secret(self) -> None:
        token = fake.signed(GOOD, fake.public_pem(RSA_KEY), algorithm="HS256")

        assert verify(token) is IdTokenError.ALGORITHM

    @pytest.mark.parametrize("algorithm", ["RS1", "RS384", "RS512", "ES512", "EdDSA"])
    def test_an_algorithm_off_the_list_is_refused(self, algorithm: str) -> None:
        token = fake.signed(GOOD, RSA_KEY, algorithm=algorithm)

        assert verify(token) is IdTokenError.ALGORITHM

    def test_a_key_of_somebody_else_is_refused(self) -> None:
        assert verify(fake.signed(GOOD, OTHER_KEY)) is IdTokenError.SIGNATURE

    def test_a_changed_claim_is_refused(self) -> None:
        header, _, proof = fake.signed(GOOD, RSA_KEY).split(".")
        changed = fake.encoded(json.dumps({**GOOD, "sub": "bob-1"}).encode())

        assert verify(f"{header}.{changed}.{proof}") is IdTokenError.SIGNATURE

    def test_a_key_that_the_token_brings_along_is_not_used(self) -> None:
        own = ec.generate_private_key(ec.SECP256R1())
        brought = fake.published(own, "key-2")

        token = fake.signed(
            GOOD,
            own,
            algorithm="ES256",
            key_id="key-2",
            jwk=brought,
            jku="https://e.example",
        )

        assert verify(token) is IdTokenError.SIGNATURE

    @pytest.mark.parametrize("key_id", ["key-9", None])
    def test_a_key_id_that_is_unknown_or_missing_is_refused(
        self, key_id: str | None
    ) -> None:
        token = fake.signed(GOOD, RSA_KEY, key_id=key_id)

        assert verify(token) is IdTokenError.UNKNOWN_KEY

    def test_a_key_serves_only_the_algorithm_it_is_published_for(self) -> None:
        keys = keys_of(fake.published(RSA_KEY, "key-1", alg="RS256"))
        token = fake.signed(GOOD, RSA_KEY, algorithm="PS256")

        assert verify(token, keys=keys) is IdTokenError.ALGORITHM

    def test_a_header_that_must_be_understood_is_refused(self) -> None:
        token = fake.signed(GOOD, RSA_KEY, crit=["surprise"], surprise=1)

        assert verify(token) is IdTokenError.SIGNATURE

    @pytest.mark.parametrize("token", ["", "a", "a.b", "a.b.c", "....", "é.é.é"])
    def test_what_is_no_token_is_refused(self, token: str) -> None:
        assert verify(token) is IdTokenError.MALFORMED


class TestClaims:
    @pytest.mark.parametrize(
        ("changes", "error"),
        [
            ({"iss": "https://evil.example"}, IdTokenError.ISSUER),
            ({"iss": f"{ISSUER}/"}, IdTokenError.ISSUER),
            ({"aud": "another-client"}, IdTokenError.AUDIENCE),
            ({"aud": []}, IdTokenError.AUDIENCE),
            ({"aud": [CLIENT, "another-client"]}, IdTokenError.AUDIENCE),
            ({"azp": "another-client"}, IdTokenError.AUDIENCE),
            ({"exp": _SECONDS - 61}, IdTokenError.EXPIRED),
            ({"iat": _SECONDS + 61}, IdTokenError.NOT_YET_VALID),
            ({"nbf": _SECONDS + 61}, IdTokenError.NOT_YET_VALID),
            ({"nonce": "nonce-of-another-login"}, IdTokenError.NONCE),
            ({"nonce": ""}, IdTokenError.NONCE),
            ({"sub": ""}, IdTokenError.SUBJECT),
            ({"sub": "a" * 256}, IdTokenError.SUBJECT),
            ({"sub": "ann\n1"}, IdTokenError.SUBJECT),
            ({"exp": "never"}, IdTokenError.MALFORMED),
            ({"sub": 7}, IdTokenError.MALFORMED),
        ],
        ids=str,
    )
    def test_a_token_that_is_not_for_this_login_is_refused(
        self, changes: dict[str, object], error: IdTokenError
    ) -> None:
        assert verify(fake.signed({**GOOD, **changes}, RSA_KEY)) is error

    @pytest.mark.parametrize(
        ("given", "seconds"),
        [
            (_SECONDS - 60, _SECONDS - 60),
            (_SECONDS - 0.5, _SECONDS - 0.5),
            (0, 0),
            # A time to come would stay recent for longer.
            (_SECONDS + 86_400, _SECONDS),
            (10**400, _SECONDS),
            (-1, None),
            (True, None),
            (str(_SECONDS), None),
            (None, None),
        ],
        ids=lambda value: str(value)[:12],
    )
    def test_the_time_of_the_login_is_read_and_never_lies_ahead(
        self, given: object, seconds: float | None
    ) -> None:
        claims = verify(fake.signed({**GOOD, "auth_time": given}, RSA_KEY))

        assert not is_error(claims)

        assert claims.authenticated_at == (
            None if seconds is None else datetime.fromtimestamp(seconds, tz=UTC)
        )

    @pytest.mark.parametrize("name", ["iss", "aud", "sub", "exp", "iat"])
    def test_a_claim_that_must_be_there_is_missed(self, name: str) -> None:
        claims = {key: value for key, value in GOOD.items() if key != name}

        assert verify(fake.signed(claims, RSA_KEY)) is IdTokenError.MALFORMED

    def test_a_token_without_a_nonce_is_refused(self) -> None:
        claims = {key: value for key, value in GOOD.items() if key != "nonce"}

        assert verify(fake.signed(claims, RSA_KEY)) is IdTokenError.NONCE
        assert verify(fake.signed(claims, RSA_KEY), nonce="") is IdTokenError.NONCE

    @pytest.mark.parametrize(
        "changes",
        [
            {"aud": [CLIENT]},
            {"aud": [CLIENT, "another-client"], "azp": CLIENT},
            {"exp": _SECONDS - 59},
            {"iat": _SECONDS + 59},
        ],
        ids=str,
    )
    def test_what_the_standard_allows_is_accepted(
        self, changes: dict[str, object]
    ) -> None:
        assert not is_error(verify(fake.signed({**GOOD, **changes}, RSA_KEY)))

    def test_google_may_leave_out_the_scheme_and_nobody_else(self) -> None:
        google = "https://accounts.google.com"
        token = fake.signed({**GOOD, "iss": "accounts.google.com"}, RSA_KEY)
        bare = fake.signed({**GOOD, "iss": ISSUER.removeprefix("https://")}, RSA_KEY)

        claims = verify(token, issuer=google)

        assert not is_error(claims)
        assert claims.issuer == google
        assert verify(bare) is IdTokenError.ISSUER


class TestKeys:
    @pytest.mark.filterwarnings("ignore:Key size should be")
    def test_a_key_that_cannot_be_used_does_not_cost_the_others(self) -> None:
        weak = rsa.generate_private_key(65_537, 1_024)

        keys = keys_of(
            fake.published(weak, "weak"),
            fake.published(RSA_KEY, "for-encryption", use="enc"),
            {"kty": "oct", "kid": "shared", "k": "c2VjcmV0"},
            {"kty": "RSA", "kid": "broken", "n": "!", "e": "AQAB"},
            fake.published(RSA_KEY, "key-1"),
        )

        assert [name.id for name in keys] == ["key-1"]

    @pytest.mark.parametrize("document", [b"", b"[]", b"{}", b'{"keys": 1}'])
    def test_what_is_no_key_set_is_refused(self, document: bytes) -> None:
        assert id_token.read_keys(document) is None
