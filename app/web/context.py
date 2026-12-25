import uuid
from dataclasses import dataclass
from typing import override

from app import keys
from app import settings
from app.adapters import clock
from app.adapters.clock import ImplementsClock
from app.adapters.database import ImplementsDatabase
from app.adapters.ids import ImplementsIds
from app.keys import Keyrings
from app.repositories.account_data import AccountDataRepository
from app.repositories.audit_log import AuditLogRepository
from app.repositories.consents import ConsentRepository
from app.repositories.delivery_history import DeliveryHistoryRepository
from app.repositories.email_events import EmailEventRepository
from app.repositories.login_tokens import LoginTokenRepository
from app.repositories.operator_sources import OperatorSourceRepository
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


class TimeOrderedIds(ImplementsIds):
    __slots__ = ()

    @override
    def new(self) -> str:
        return str(uuid.uuid7())


@dataclass(frozen=True, slots=True)
class WebContext:
    """What the API process and the operator commands may use. There is no model, no
    mail provider and no HTTP client, so no request can reach one."""

    database: ImplementsDatabase
    clock: ImplementsClock
    ids: ImplementsIds
    keys: Keyrings
    account_data: AccountDataRepository
    audit_log: AuditLogRepository
    consents: ConsentRepository
    deliveries: DeliveryHistoryRepository
    email_events: EmailEventRepository
    login_tokens: LoginTokenRepository
    operator_sources: OperatorSourceRepository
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
) -> WebContext:
    return WebContext(
        database=database,
        clock=clock,
        ids=ids,
        keys=keyrings,
        account_data=AccountDataRepository(database),
        audit_log=AuditLogRepository(database),
        consents=ConsentRepository(database),
        deliveries=DeliveryHistoryRepository(database),
        email_events=EmailEventRepository(database),
        login_tokens=LoginTokenRepository(database),
        operator_sources=OperatorSourceRepository(database),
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


def default(database: ImplementsDatabase) -> WebContext:
    return create_context(
        database,
        clock=clock.default(),
        ids=TimeOrderedIds(),
        keyrings=keys.create_keyrings(
            secret_keys=settings.SECRET_KEYS, email_hmac_keys=settings.EMAIL_HMAC_KEYS
        ),
    )
