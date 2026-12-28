"""An identity provider on this machine, with its own keys. It speaks HTTP, so the whole
way from the button to the session is tested, and it signs with `cryptography` alone, so
no mistake of the library that checks the tokens is made twice.

It is strict where a real one is: a code works once, for the client, the address and the
PKCE verifier it was made for. What a hostile or broken one would send is set on it."""

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import ssl
import time
from collections import Counter
from collections.abc import AsyncGenerator
from collections.abc import Callable
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from dataclasses import field
from urllib.parse import parse_qsl
from urllib.parse import unquote
from urllib.parse import urlencode
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

CLIENT_ID = "digest-client"
# The canary of `tests/test.env`.
CLIENT_SECRET = "canary-oidc-secret-1b9e6d3f70"
DISCOVERY = "/.well-known/openid-configuration"
AUTHORIZE = "/authorize"
TOKEN = "/token"
KEYS = "/keys"
# Handed out, and never to be read, stored or logged.
ACCESS, REFRESH = "never-read-1", "never-read-2"
_PSS = padding.PSS(padding.MGF1(hashes.SHA256()), padding.PSS.DIGEST_LENGTH)

type Claims = dict[str, object]
type PrivateKey = rsa.RSAPrivateKey | ec.EllipticCurvePrivateKey


def encoded(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def challenge_of(verifier: str) -> str:
    """S256 of RFC 7636."""

    return encoded(hashlib.sha256(verifier.encode()).digest())


def _number(value: int, length: int | None = None) -> str:
    return encoded(value.to_bytes(length or (value.bit_length() + 7) // 8, "big"))


def public_pem(key: PrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def published(key: PrivateKey, key_id: str, **others: object) -> dict[str, object]:
    """The entry of a public key in the set."""

    if isinstance(key, rsa.RSAPrivateKey):
        numbers = key.public_key().public_numbers()
        parts = {"kty": "RSA", "n": _number(numbers.n), "e": _number(numbers.e)}
    else:
        point = key.public_key().public_numbers()

        parts = {
            "kty": "EC",
            "crv": "P-256",
            "x": _number(point.x, 32),
            "y": _number(point.y, 32),
        }

    return {**parts, "kid": key_id, "use": "sig", **others}


def signature(key: PrivateKey | bytes, algorithm: str, content: bytes) -> bytes:
    """`none` and a shared secret are there for the attacks."""

    if isinstance(key, bytes):
        return hmac.digest(key, content, "sha256")

    if algorithm == "none":
        return b""

    if isinstance(key, ec.EllipticCurvePrivateKey):
        r, s = decode_dss_signature(key.sign(content, ec.ECDSA(hashes.SHA256())))

        return r.to_bytes(32, "big") + s.to_bytes(32, "big")

    scheme = _PSS if algorithm == "PS256" else padding.PKCS1v15()

    return key.sign(content, scheme, hashes.SHA256())


def signed(
    claims: Mapping[str, object],
    key: PrivateKey | bytes,
    *,
    key_id: str | None = "key-1",
    algorithm: str = "RS256",
    **header: object,
) -> str:
    names = {"alg": algorithm, "typ": "JWT", **header}

    if key_id is not None:
        names["kid"] = key_id

    content = ".".join(encoded(json.dumps(part).encode()) for part in (names, claims))

    return f"{content}.{encoded(signature(key, algorithm, content.encode()))}"


def person(subject: str, email: str | None = None, **claims: object) -> Claims:
    """Somebody with an account at the provider, which vouches for the address."""

    if email is None:
        return {"sub": subject, **claims}

    return {"sub": subject, "email": email, "email_verified": True, **claims}


@dataclass
class _Code:
    fields: dict[str, str]
    claims: Claims


@dataclass
class FakeIdentityProvider:
    port: int = 0
    scheme: str = "http"
    private: rsa.RSAPrivateKey = field(
        default_factory=lambda: rsa.generate_private_key(65_537, 2_048)
    )
    key_id: str = "key-1"
    # What it says instead of the truth.
    discovery: dict[str, object] = field(default_factory=dict)
    token_claims: Claims = field(default_factory=dict)
    forge: Callable[[Claims], str] | None = None
    status: int = 200
    # When the person last typed a password there. Whoever comes later than `max_age`
    # after that types it again, and only that wish puts the time into the token.
    typed_at: float = field(default_factory=time.time)
    answers: dict[str, tuple[int, bytes]] = field(default_factory=dict)
    # Cleared, it holds every answer of the token endpoint back.
    gate: asyncio.Event = field(default_factory=asyncio.Event)
    asked: Counter[str] = field(default_factory=Counter)
    # What came to the token endpoint, and the tokens that left it.
    exchanges: list[dict[str, str]] = field(default_factory=list)
    issued: list[str] = field(default_factory=list)
    _codes: dict[str, _Code] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.gate.set()

    @property
    def issuer(self) -> str:
        return f"{self.scheme}://127.0.0.1:{self.port}/realm"

    def rotate(self, key_id: str) -> None:
        self.private = rsa.generate_private_key(65_537, 2_048)
        self.key_id = key_id

    def log_in(self, url: str, who: Claims) -> str:
        """What the provider does with a browser that comes with `url` and logs in: the
        address it is sent back to."""

        parts = urlsplit(url)
        assert parts.path == f"/realm{AUTHORIZE}"
        fields = dict(parse_qsl(parts.query))
        assert fields["response_type"] == "code"
        assert fields["client_id"] == CLIENT_ID
        assert fields["code_challenge_method"] == "S256"
        assert "openid" in fields["scope"].split()
        code = secrets.token_urlsafe(24)
        self._codes[code] = _Code(fields, who)

        return self.answer_to(url, code=code)

    @staticmethod
    def answer_to(url: str, **fields: str) -> str:
        asked = dict(parse_qsl(urlsplit(url).query))

        return (
            f"{asked['redirect_uri']}?{urlencode({'state': asked['state'], **fields})}"
        )

    def documents(self) -> dict[str, dict[str, object]]:
        return {
            DISCOVERY: {
                "issuer": self.issuer,
                "authorization_endpoint": f"{self.issuer}{AUTHORIZE}",
                "token_endpoint": f"{self.issuer}{TOKEN}",
                "jwks_uri": f"{self.issuer}{KEYS}",
                "response_types_supported": ["code"],
                "id_token_signing_alg_values_supported": ["RS256"],
                "token_endpoint_auth_methods_supported": ["client_secret_basic"],
                "claims_supported": ["sub", "auth_time"],
                **self.discovery,
            },
            KEYS: {"keys": [published(self.private, self.key_id, alg="RS256")]},
        }

    def _is_client(self, headers: Mapping[str, str], fields: dict[str, str]) -> bool:
        scheme, _, given = headers.get("authorization", "").partition(" ")

        if scheme.lower() == "basic":
            name, _, secret = base64.b64decode(given).decode().partition(":")

            return (unquote(name), unquote(secret)) == (CLIENT_ID, CLIENT_SECRET)

        return (fields.get("client_id"), fields.get("client_secret")) == (
            CLIENT_ID,
            CLIENT_SECRET,
        )

    def _exchange(
        self, headers: Mapping[str, str], fields: dict[str, str]
    ) -> tuple[int, dict[str, object]]:
        self.exchanges.append(fields)

        if not self._is_client(headers, fields):
            return 401, {"error": "invalid_client"}

        code = self._codes.pop(fields.get("code", ""), None)

        if (
            code is None
            or fields.get("grant_type") != "authorization_code"
            or fields.get("redirect_uri") != code.fields["redirect_uri"]
            or challenge_of(fields.get("code_verifier", ""))
            != code.fields["code_challenge"]
        ):
            return 400, {
                "error": "invalid_grant",
                "error_description": "a text that nobody should repeat",
            }

        now = int(time.time())
        max_age = code.fields.get("max_age")

        if max_age is not None and now - self.typed_at > int(max_age):
            self.typed_at = now

        claims: Claims = {
            "iss": self.issuer,
            "aud": CLIENT_ID,
            "iat": now,
            "exp": now + 300,
            "nonce": code.fields["nonce"],
            **({} if max_age is None else {"auth_time": int(self.typed_at)}),
            **code.claims,
            **self.token_claims,
        }

        token = (
            signed(claims, self.private, key_id=self.key_id)
            if self.forge is None
            else self.forge(claims)
        )

        self.issued.append(token)

        return 200, {
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "token_type": "Bearer",
            "id_token": token,
        }

    async def answer(
        self, path: str, headers: Mapping[str, str], body: bytes
    ) -> tuple[int, bytes]:
        path = path.removeprefix("/realm")
        self.asked[path] += 1

        if path in self.answers:
            return self.answers[path]

        if self.status != 200:
            return self.status, b"{}"

        if path == TOKEN:
            await self.gate.wait()
            status, document = self._exchange(headers, dict(parse_qsl(body.decode())))

            return status, json.dumps(document).encode()

        documents = self.documents()

        if path not in documents:
            return 404, b"{}"

        return 200, json.dumps(documents[path]).encode()


@asynccontextmanager
async def running(
    tls: ssl.SSLContext | None = None,
) -> AsyncGenerator[FakeIdentityProvider]:
    provider = FakeIdentityProvider(scheme="http" if tls is None else "https")

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        path = head[0].split(" ")[1]

        headers = {
            name.lower(): value.strip()
            for name, _, value in (line.partition(":") for line in head[1:] if line)
        }

        body = await reader.readexactly(int(headers.get("content-length", "0")))
        status, answer = await provider.answer(path, headers, body)
        extra = f"location: {answer.decode()}\r\n" if status in {301, 302} else ""

        writer.write(
            f"HTTP/1.1 {status} X\r\ncontent-type: application/json\r\n{extra}"
            f"content-length: {len(answer)}\r\nconnection: close\r\n\r\n".encode()
            + answer
        )

        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=tls)
    provider.port = server.sockets[0].getsockname()[1]

    yield provider

    provider.gate.set()
    server.close()
