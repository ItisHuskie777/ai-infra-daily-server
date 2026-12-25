from app.adapters.database import ImplementsDatabase


class ConsentRepository:
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def request(
        self, consent_id: str, *, user_id: str, text_version: str, ip: str | None
    ) -> None:
        """Takes the place of a request that was never confirmed. For an id that no user
        has, both statements run and change nothing."""

        await self._db.execute(
            "DELETE FROM consents WHERE user_id = ? AND confirmed_at IS NULL",
            (user_id,),
        )

        await self._db.execute(
            "INSERT INTO consents (id, user_id, text_version, requested_at, ip) "
            "SELECT ?, u.id, ?, app_now(), ? FROM users u WHERE u.id = ?",
            (consent_id, text_version, ip, user_id),
        )

    async def confirm(self, user_id: str) -> None:
        await self._db.execute(
            "UPDATE consents SET confirmed_at = app_now() "
            "WHERE user_id = ? AND confirmed_at IS NULL",
            (user_id,),
        )
