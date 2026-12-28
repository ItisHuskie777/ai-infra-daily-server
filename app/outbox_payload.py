from datetime import datetime

from app.models import Model
from app.models import ReaderLanguage


class OutboxPayload(Model):
    url: str
    expires_at: datetime
    language: ReaderLanguage = ReaderLanguage.EN
    # To type in the browser that waits; empty when none does.
    code: str = ""
