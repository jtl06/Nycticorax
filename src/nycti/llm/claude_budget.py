"""Claude prompt metering and one rolling ledger shared across profiles and restarts."""
import json
import time
from typing import NamedTuple
from uuid import uuid4

from sqlalchemy import update

from nycti.db.models import AppState

WINDOW = 32 * 86400
KEY = "claude:rolling_spend:v1"


class InvalidBilling(ValueError):
    """Do not release a hold or continue an experiment on unverifiable billing."""


class ClaudeProfile(NamedTuple):
    model: str
    effort: str
    speed: str
    # Nanodollars per token: reads can cost less than one ledger microdollar.
    fresh: int
    output: int
    write: int
    read: int

    def charge(self, fresh: int, output: int, write: int = 0, read: int = 0) -> int:
        nano = fresh * self.fresh + output * self.output + write * self.write + read * self.read
        return (nano + 999) // 1000  # Round up once per call, never once per token.

    def reserve_cost(self, input_bound: int, output_bound: int, *, cacheable: bool) -> int:
        # Never depend on a cache hit to stay inside the limit.
        if cacheable:
            return self.charge(0, output_bound, write=input_bound)
        return self.charge(input_bound, output_bound)


class ClaudeTokens(NamedTuple):
    fresh: int
    output: int
    write: int
    read: int

    @property
    def inputs(self) -> int:
        return self.fresh + self.write + self.read

    @classmethod
    def parse(cls, usage: dict, *, cacheable: bool, input_bound: int, output_bound: int) -> "ClaudeTokens":
        def count(value: object) -> int:
            if type(value) is not int or value < 0:
                raise InvalidBilling("Invalid Claude token counter")
            return value

        counts = cls(count(usage.get("input_tokens")), count(usage.get("output_tokens")),
                     count(usage.get("cache_creation_input_tokens", 0)), count(usage.get("cache_read_input_tokens", 0)))
        if not 0 < counts.inputs <= input_bound or counts.output > output_bound:
            raise InvalidBilling("Claude usage outside reservation bounds")
        if not cacheable and (counts.write or counts.read):
            raise InvalidBilling("Unexpected Claude cache billing")
        breakdown = usage.get("cache_creation")
        if breakdown is not None and (
            not isinstance(breakdown, dict)
            or count(breakdown.get("ephemeral_5m_input_tokens", 0)) != counts.write
            or count(breakdown.get("ephemeral_1h_input_tokens", 0))
        ):
            raise InvalidBilling("Expected five-minute Claude writes only")
        return counts


class ClaudeBudget:
    def __init__(self, database, credit_usd: int, clock=time.time, *, cap_usd: int | None = None):
        self.sessions = database.session_factory
        self.limit = credit_usd * 900_000
        if cap_usd is not None:
            self.limit = min(self.limit, cap_usd * 1_000_000)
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
            # Acquire the SQLite write lock before reading.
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
