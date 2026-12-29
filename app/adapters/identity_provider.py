import asyncio
import base64
from abc import ABC
from abc import abstractmethod
from datetime import datetime
from datetime import timedelta
from typing import NamedTuple
from typing import override
from urllib.parse import quote
from urllib.parse import urlencode
from urllib.parse import urlsplit

import pydantic
from pydantic import ConfigDict

from app import logging
from app import settings
from app.adapters import clock
from app.adapters import http
from app.adapters import id_token
from app.adapters.clock import ImplementsClock
from app.adapters.http import HttpResponse
from app.adapters.http import HttpxClient
from app.adapters.id_token import Claims
from app.adapters.id_token import KeyName
from app.adapters.id_token import SigningKeys
from app.models import Model
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error

logger = logging.get_logger(__name__)

_DISCOVERY_PATH = "/.well-known/openid-configuration"
_SCOPE = "openid email"
_TIMEOUT_SECONDS = 5.0
# These documents have a few kilobytes; the largest providers publish some dozen keys.
_MAX_DOCUMENT_BYTES = 512 * 1024
# Microsoft asks for an hour between two looks at the keys, and for a day at most.
_FRESH = timedelta(hours=1)
_USABLE = timedelta(hours=24)
# The least time between two attempts, whatever asks for one. A key that nobody knows
# and a provider that is away so cost a request in this time and not one per visitor.
_BETWEEN_ATTEMPTS = timedelta(seconds=30)
# Codes that are exchanged at the same time, and the requests that may wait for that. A
# flood of invented codes takes no more of the provider and of this process.
_EXCHANGES_AT_ONCE = 12
_EXCHANGES_WAITING = 100
_BASIC = "client_secret_basic"
_POST = "client_secret_post"
# RFC 6749, section 5.2. Anything else in an answer is not repeated in the log.
_KNOWN_ERRORS = frozenset(
    {
        "invalid_request",
        "invalid_client",
        "invalid_grant",
        "unauthorized_client",
        "unsupported_grant_type",
        "invalid_scope",
    }
)


class ProviderError(ServiceError):
    # It does not answer, or not with what the standard says.
    UNAVAILABLE = "unavailable"
    # Too many logins at the same moment.
    BUSY = "busy"
    # The code is spent, too old or not the one of this browser.
    CODE_REFUSED = "code_refused"
    # The provider does not accept this service. An operator has to look.
    CLIENT_REFUSED = "client_refused"
    # The answer comes from another provider than the one that was asked.
    WRONG_SENDER = "wrong_sender"
    TOKEN_REFUSED = "token_refused"  # nosec B105

    @override
    def service(self) -> str:
        return "identity_provider"


class ImplementsIdentityProvider(ABC):
    @abstractmethod
    async def login_url(
        self,
        *,
        state: str,
        nonce: str,
        challenge: str,
        max_age: timedelta | None = None,
    ) -> OnSuccess[str]:
        """Where to send the browser. `challenge` is that of PKCE, by S256. A person who
        proved longer ago than `max_age` who they are is asked again. The browser can
        take that wish out, so `Claims.authenticated_at` has to be looked at too."""

    @abstractmethod
    async def redeem(
        self, code: str, *, verifier: str, nonce: str, sender: str | None
    ) -> OnSuccess[Claims]:
        """Exchanges the code for a token and checks that. `sender` is the parameter
        `iss` of the answer (RFC 9207). No token leaves this method."""

    @abstractmethod
    async def close(self) -> None: ...


class _Discovery(Model):
    model_config = ConfigDict(extra="ignore")

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    # The defaults are those of the standard.
    token_endpoint_auth_methods_supported: tuple[str, ...] = (_BASIC,)
    authorization_response_iss_parameter_supported: bool = False
    claims_supported: tuple[str, ...] = ()


class _TokenAnswer(Model):
    """The access token is in the answer too, and is not read."""

    model_config = ConfigDict(extra="ignore")

    id_token: str


class _ErrorAnswer(Model):
    model_config = ConfigDict(extra="ignore")

    error: str


class _Known(NamedTuple):
    discovery: _Discovery
    keys: SigningKeys
    read_at: datetime


def _parsed[T: Model](kind: type[T], body: bytes) -> T | None:
    try:
        return kind.model_validate_json(body)
    except pydantic.ValidationError:
        # NOTE: Pydantic reports an invalid document by raising.
        return None


class OidcProvider(ImplementsIdentityProvider):
    """Asks the provider for its addresses and keys when a login needs them, and not at
    the start: the service has to start and to send digests without it."""

    __slots__ = (
        "_attempted_at",
        "_client_id",
        "_client_secret",
        "_clock",
        "_exchanges",
        "_http",
        "_issuer",
        "_known",
        "_reading",
        "_redirect_uri",
        "_waiting",
    )

    def __init__(
        self,
        client: HttpxClient,
        *,
        clock: ImplementsClock,
        issuer: str,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
    ) -> None:
        self._http = client
        self._clock = clock
        self._issuer = issuer
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._known: _Known | None = None
        self._attempted_at: datetime | None = None
        self._reading = asyncio.Lock()
        self._exchanges = asyncio.Semaphore(_EXCHANGES_AT_ONCE)
        self._waiting = 0

    @override
    async def login_url(
        self,
        *,
        state: str,
        nonce: str,
        challenge: str,
        max_age: timedelta | None = None,
    ) -> OnSuccess[str]:
        known = await self._current()

        if known is None:
            return ProviderError.UNAVAILABLE

        endpoint = known.discovery.authorization_endpoint

        fields = urlencode(
            {
                "response_type": "code",
                "client_id": self._client_id,
                "redirect_uri": self._redirect_uri,
                "scope": _SCOPE,
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                **(
                    {}
                    if max_age is None
                    else {"max_age": str(int(max_age.total_seconds()))}
                ),
            }
        )

        return f"{endpoint}{'&' if '?' in endpoint else '?'}{fields}"

    @override
    async def redeem(
        self, code: str, *, verifier: str, nonce: str, sender: str | None
    ) -> OnSuccess[Claims]:
        known = await self._current()

        if known is None:
            return ProviderError.UNAVAILABLE

        is_named = known.discovery.authorization_response_iss_parameter_supported

        if sender != self._issuer and (sender is not None or is_named):
            return ProviderError.WRONG_SENDER

        if self._waiting >= _EXCHANGES_WAITING:
            return ProviderError.BUSY

        self._waiting += 1

        try:
            async with self._exchanges:
                token = await self._exchange(known.discovery, code, verifier)
        finally:
            self._waiting -= 1

        return token if is_error(token) else await self._checked(token, nonce)

    @override
    async def close(self) -> None:
        await self._http.close()

    async def _checked(self, token: str, nonce: str) -> OnSuccess[Claims]:
        name = id_token.key_name(token)
        known = await self._current(None if is_error(name) else name)

        if known is None:
            return ProviderError.UNAVAILABLE

        claims = id_token.verify(
            token,
            known.keys,
            issuer=self._issuer,
            client_id=self._client_id,
            nonce=nonce,
            now=self._clock.now(),
        )

        if is_error(claims):
            logger.warning("ID token refused.", extra={"reason": claims.value})

            return ProviderError.TOKEN_REFUSED

        # NOTE: Google can neither ask a person again nor say when it last did. There a
        # login counts as a proof, or nobody could delete their account. A provider that
        # knows the claim and leaves it out is not believed: the browser decides whether
        # `max_age` reaches it.
        if (
            claims.authenticated_at is None
            and "auth_time" not in known.discovery.claims_supported
        ):
            return claims.model_copy(update={"authenticated_at": self._clock.now()})

        return claims

    async def _exchange(
        self, discovery: _Discovery, code: str, verifier: str
    ) -> OnSuccess[str]:
        fields = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self._redirect_uri,
            "code_verifier": verifier,
        }

        headers: dict[str, str] = {"accept": "application/json"}
        methods = discovery.token_endpoint_auth_methods_supported

        if _BASIC in methods or _POST not in methods:
            # NOTE: RFC 6749, section 2.3.1: both are form-encoded before they are put
            # together, or a colon in one would end the name.
            pair = f"{quote(self._client_id, '')}:{quote(self._client_secret, '')}"
            encoded = base64.b64encode(pair.encode()).decode("ascii")
            headers["authorization"] = f"Basic {encoded}"
        else:
            fields["client_id"] = self._client_id
            fields["client_secret"] = self._client_secret

        response = await self._http.post_form(
            discovery.token_endpoint,
            fields,
            headers=headers,
            timeout_seconds=_TIMEOUT_SECONDS,
        )

        if is_error(response):
            return self._unusable(response.value)

        if response.status != 200:
            return self._refusal(response)

        answer = _parsed(_TokenAnswer, response.body)

        return self._unusable("token_answer") if answer is None else answer.id_token

    def _refusal(self, response: HttpResponse) -> ProviderError:
        # NOTE: 429 and the errors of the server are no judgement of the request.
        if response.status not in {400, 401, 403}:
            return self._unusable("token_status")

        answer = _parsed(_ErrorAnswer, response.body)
        error = "" if answer is None else answer.error

        if error == "invalid_grant":
            return ProviderError.CODE_REFUSED

        logger.warning(
            "The identity provider refuses this service.",
            extra={
                "status": response.status,
                "error": error if error in _KNOWN_ERRORS else "other",
            },
        )

        return ProviderError.CLIENT_REFUSED

    def _unusable(self, reason: str) -> ProviderError:
        logger.warning(
            "The identity provider cannot be used.", extra={"reason": reason}
        )

        return ProviderError.UNAVAILABLE

    async def _current(self, wanted: KeyName | None = None) -> _Known | None:
        """What is known of the provider, read again when it is old or lacks the key
        `wanted`. What was read last is used for a day while the provider is away."""

        if self._is_fresh(wanted) or (
            self._reading.locked() and self._usable() is not None and wanted is None
        ):
            return self._known

        async with self._reading:
            if not self._is_fresh(wanted) and self._may_attempt():
                self._attempted_at = self._clock.now()
                read = await self._read()

                if not is_error(read):
                    self._known = read

        return self._usable()

    def _is_fresh(self, wanted: KeyName | None) -> bool:
        return (
            self._known is not None
            and self._clock.now() - self._known.read_at < _FRESH
            and (wanted is None or wanted in self._known.keys)
        )

    def _usable(self) -> _Known | None:
        if self._known is None or self._clock.now() - self._known.read_at >= _USABLE:
            return None

        return self._known

    def _may_attempt(self) -> bool:
        return (
            self._attempted_at is None
            or self._clock.now() - self._attempted_at >= _BETWEEN_ATTEMPTS
        )

    async def _read(self) -> OnSuccess[_Known]:
        discovery = await self._discover()

        if is_error(discovery):
            return discovery

        body = await self._document(discovery.jwks_uri)

        if is_error(body):
            return body

        keys = id_token.read_keys(body)

        if not keys:
            return self._unusable("keys_malformed")

        return _Known(discovery, keys, self._clock.now())

    async def _discover(self) -> OnSuccess[_Discovery]:
        body = await self._document(f"{self._issuer.rstrip('/')}{_DISCOVERY_PATH}")

        if is_error(body):
            return body

        discovery = _parsed(_Discovery, body)

        if discovery is None:
            return self._unusable("discovery_malformed")

        # NOTE: OpenID Connect Discovery, section 4.3. Without this the address of one
        # provider could hand out the keys of another.
        if discovery.issuer != self._issuer:
            return self._unusable("discovery_issuer")

        if not all(
            self._is_endpoint(url)
            for url in (
                discovery.authorization_endpoint,
                discovery.token_endpoint,
                discovery.jwks_uri,
            )
        ):
            return self._unusable("discovery_endpoint")

        return discovery

    async def _document(self, url: str) -> OnSuccess[bytes]:
        response = await self._http.get(
            url,
            headers={"accept": "application/json"},
            timeout_seconds=_TIMEOUT_SECONDS,
        )

        if is_error(response):
            return self._unusable(response.value)

        # NOTE: The client follows redirects, and these documents have none: keys come
        # from the address that the provider names.
        if response.url != url or response.status != 200:
            return self._unusable("document_status")

        if len(response.body) > _MAX_DOCUMENT_BYTES:
            return self._unusable("document_size")

        return response.body

    def _is_endpoint(self, url: str) -> bool:
        """`https`, or plain HTTP on this machine when the issuer is there too."""

        try:
            parts = urlsplit(url)
        except ValueError:
            # NOTE: urlsplit raises on a malformed host and has no other form.
            return False

        if parts.scheme == "http":
            return (
                self._issuer.startswith("http://")
                and parts.hostname in settings.LOOPBACK_HOSTS
            )

        return parts.scheme == "https" and parts.hostname is not None


def create(
    *,
    clock: ImplementsClock,
    issuer: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    is_private_allowed: bool = False,
    ca_file: str = "",
) -> OidcProvider:
    return OidcProvider(
        http.create(
            user_agent=settings.USER_AGENT,
            private_origins=(issuer,) if is_private_allowed else (),
            ca_file=ca_file,
        ),
        clock=clock,
        issuer=issuer,
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
    )


def default() -> ImplementsIdentityProvider | None:
    """None while readers log in by mail."""

    if settings.OIDC_ISSUER == "":
        return None

    return create(
        clock=clock.default(),
        issuer=settings.OIDC_ISSUER,
        client_id=settings.OIDC_CLIENT_ID,
        client_secret=settings.OIDC_CLIENT_SECRET,
        redirect_uri=f"{settings.PUBLIC_BASE_URL}/oidc/callback",
        is_private_allowed=settings.OIDC_ALLOW_PRIVATE_ADDRESS,
        ca_file=settings.OIDC_CA_FILE,
    )
