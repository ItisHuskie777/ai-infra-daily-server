from app.adapters.database import ImplementsDatabase


class ConsentRepository:
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def add(
        self,
        consent_id: str,
        *,
        user_id: str,
        text_version: str,
        requested_at: str,
        ip: str,
    ) -> None:
        """`requested_at` is when the mail with the link was asked for, and `ip` is that
        of the client that agreed, which can be another one."""

        await self._db.execute(
            "INSERT INTO consents "
            "(id, user_id, text_version, requested_at, confirmed_at, ip) "
            "VALUES (?, ?, ?, ?, app_now(), ?)",
            (consent_id, user_id, text_version, requested_at, ip),
        )
