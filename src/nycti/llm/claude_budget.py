"""One rolling ledger shared across Claude models and restarts, in integer microdollars."""
import json
import time
from uuid import uuid4

from sqlalchemy import update

from nycti.db.models import AppState

WINDOW = 32 * 86400
KEY = "claude:rolling_spend:v1"


class ClaudeBudget:
    def __init__(self, database, credit_usd: int, clock=time.time):
        self.sessions = database.session_factory
        self.limit = credit_usd * 900_000
        self.clock = clock

    async def reserve(self, amount: int) -> str | None:
        if not 0 < amount <= self.limit:
            return None
        return await self._record(amount, None)

    async def settle(self, ticket: str, amount: int) -> None:
        if not ticket or amount < 0:
            raise ValueError("Invalid Claude settlement")
        await self._record(amount, ticket)

    async def _record(self, amount, ticket):
        async with self.sessions.begin() as session:
            # Acquire the SQLite write lock / Postgres row lock before reading.
            # Concurrent first inserts may conflict; the caller then skips Claude.
            await session.execute(update(AppState).where(AppState.key == KEY).values(value=AppState.value))
            row = await session.get(AppState, KEY)
            now = self.clock()
            entries = json.loads(row.value) if row else {}
            entries = {k: v for k, v in entries.items() if v[0] > now - WINDOW}
            if ticket is None:
                if sum(v[1] for v in entries.values()) + amount > self.limit:
                    return None
                ticket = uuid4().hex
            if amount:
                entries[ticket] = [now, amount]
            else:
                entries.pop(ticket, None)
            if row is None:
                row = AppState(key=KEY)
                session.add(row)
            row.value = json.dumps(entries, separators=(",", ":"))
            return ticket
