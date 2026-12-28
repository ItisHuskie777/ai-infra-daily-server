from dataclasses import dataclass

from app import keys
from app import settings
from app.adapters import clock
from app.adapters import ids
from app.adapters.clock import ImplementsClock
from app.adapters.database import ImplementsDatabase
from app.adapters.identity_provider import ImplementsIdentityProvider
from app.adapters.ids import ImplementsIds
from app.keys import Keyrings
from app.repositories.account_data import AccountDataRepository
from app.repositories.audit_log import AuditLogRepository
from app.repositories.consents import ConsentRepository
from app.repositories.deliveries import DeliveryRepository
from app.repositories.delivery_history import DeliveryHistoryRepository
from app.repositories.edition_control import EditionControl
from app.repositories.email_events import EmailEventRepository
from app.repositories.identities import IdentityRepository
from app.repositories.login_tokens import LoginTokenRepository
from app.repositories.outbox_queue import OutboxQueueRepository
from app.repositories.rate_limits import RateLimitRepository
from app.repositories.reactions import ReactionRepository
from app.repositories.schema_version import SchemaVersionRepository
from app.repositories.sessions import SessionRepository
from app.repositories.sources import SourceRepository
from app.repositories.suppressions import SuppressionRepository
from app.repositories.system_flags import SystemFlagRepository
from app.repositories.user_sources import UserSourceRepository
from app.repositories.users import UserRepository


@dataclass(frozen=True, slots=True)
class WebContext:
    """What the API process and the operator commands may use. There is no model
    and no mail provider, so no request can reach one. The one service that a request
    can make this process ask is the identity provider."""

    database: ImplementsDatabase
    clock: ImplementsClock
    ids: ImplementsIds
    keys: Keyrings
    # None for a command, and while readers log in by mail.
    identity_provider: ImplementsIdentityProvider | None
    account_data: AccountDataRepository
    audit_log: AuditLogRepository
    consents: ConsentRepository
    deliveries: DeliveryRepository
    delivery_history: DeliveryHistoryRepository
    edition_control: EditionControl
    email_events: EmailEventRepository
    identities: IdentityRepository
    login_tokens: LoginTokenRepository
    outbox: OutboxQueueRepository
    rate_limits: RateLimitRepository
    reactions: ReactionRepository
    schema_version: SchemaVersionRepository
    sessions: SessionRepository
    sources: SourceRepository
    suppressions: SuppressionRepository
    system_flags: SystemFlagRepository
    user_sources: UserSourceRepository
    users: UserRepository


def create_context(
    database: ImplementsDatabase,
    *,
    clock: ImplementsClock,
    ids: ImplementsIds,
    keyrings: Keyrings,
    identity_provider: ImplementsIdentityProvider | None = None,
) -> WebContext:
    return WebContext(
        database=database,
        clock=clock,
        ids=ids,
        keys=keyrings,
        identity_provider=identity_provider,
        account_data=AccountDataRepository(database),
        audit_log=AuditLogRepository(database),
        consents=ConsentRepository(database),
        deliveries=DeliveryRepository(database),
        delivery_history=DeliveryHistoryRepository(database),
        edition_control=EditionControl(database),
        email_events=EmailEventRepository(database),
        identities=IdentityRepository(database),
        login_tokens=LoginTokenRepository(database),
        outbox=OutboxQueueRepository(database),
        rate_limits=RateLimitRepository(database),
        reactions=ReactionRepository(database),
        schema_version=SchemaVersionRepository(database),
        sessions=SessionRepository(database),
        sources=SourceRepository(database),
        suppressions=SuppressionRepository(database),
        system_flags=SystemFlagRepository(database),
        user_sources=UserSourceRepository(database),
        users=UserRepository(database),
    )


def default(
    database: ImplementsDatabase,
    *,
    identity_provider: ImplementsIdentityProvider | None = None,
) -> WebContext:
    return create_context(
        database,
        clock=clock.default(),
        ids=ids.default(),
        keyrings=keys.create_keyrings(
            secret_keys=settings.SECRET_KEYS, email_hmac_keys=settings.EMAIL_HMAC_KEYS
        ),
        identity_provider=identity_provider,
    )
