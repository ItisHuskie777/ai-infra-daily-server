from datetime import datetime

from app.models import Model


class OutboxPayload(Model):
    url: str
    expires_at: datetime
