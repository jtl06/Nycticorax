from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, TypeVar
from uuid import uuid4

from sqlalchemy import case, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import DailyModelTokenCounter as Counter, ModelTokenReservation as Reservation

logger = logging.getLogger(__name__)
_T = TypeVar("_T")
_ACTIVE = "active"
_SETTLED = "settled"
_RELEASED = "released"
_UNCERTAIN = "uncertain"
_PROVIDER_EXHAUSTED = "provider_exhausted"


@dataclass(frozen=True, slots=True)
class TokenQuotaRoute:
    """The model choice and optional durable reservation for one inference."""

    requested_model: str
    model: str
    provider: str
    reasoning_effort: str | None = None
    usage_day: date | None = None
    reservation_id: str | None = None
    reserved_tokens: int = 0
    fallback_reason: str | None = None

    @property
    def used_fallback(self) -> bool:
        return self.fallback_reason is not None


def estimate_reservation_tokens(messages: object, tools: object, max_tokens: int) -> int:
    """Return a deliberately high estimate for all request and output tokens.

    UTF-8 byte length is a cheap upper bound for normal tokenizer behavior and handles non-ASCII
    prompts more safely than a chars-per-token ratio. Reservations are settled to provider-reported
    usage, so this conservatism affects only concurrent capacity.
    """
    overhead = 64 + 16 * (_collection_size(messages) + _collection_size(tools))
    return max(0, int(max_tokens)) + _serialized_bytes(messages) + _serialized_bytes(tools) + overhead


class DailyTokenQuota:
    """Fail-closed daily token routing backed by durable SQL reservations.

    A configured model gets an independent allowance per UTC calendar day. Calls without an
    allowance pass through untouched. Calls that cannot reserve capacity, including calls made
    while the database is unavailable, route to the configured unmetered fallback.
    """

    def __init__(
        self, database_or_session_factory: object, budgets: Mapping[str, int], fallback_model: str,
        fallback_reasoning_effort: str = "high", *, provider: str = "openai",
        reservation_ttl: timedelta = timedelta(minutes=30), now: Callable[[], datetime] | None = None,
    ) -> None:
        session_factory = getattr(database_or_session_factory, "session_factory", database_or_session_factory)
        if not callable(session_factory):
            raise TypeError("database_or_session_factory must provide session_factory")
        if not fallback_model.strip():
            raise ValueError("fallback_model must not be blank")
        if not provider.strip():
            raise ValueError("provider must not be blank")
        if reservation_ttl <= timedelta(0):
            raise ValueError("reservation_ttl must be positive")
        self._budgets: dict[str, int] = {}
        for model, limit in budgets.items():
            name, allowance = str(model).strip(), int(limit)
            if not name:
                raise ValueError("budget model must not be blank")
            if allowance < 0:
                raise ValueError("daily token limits must not be negative")
            self._budgets[name] = allowance
        self._session_factory: Callable[[], AsyncSession] = session_factory
        self.fallback_model = fallback_model.strip()
        self.fallback_reasoning_effort = fallback_reasoning_effort.strip() or "high"
        self.provider = provider.strip()
        self._reservation_ttl = reservation_ttl
        self._now = now or (lambda: datetime.now(timezone.utc))

    def is_limited(self, model: str) -> bool:
        return model in self._budgets and model != self.fallback_model

    async def route(self, model: str, messages: object = (), tools: object = (), max_tokens: int = 0) -> TokenQuotaRoute:
        """Reserve capacity for a model call or return the safe fallback route."""
        if not self.is_limited(model):
            return TokenQuotaRoute(requested_model=model, model=model, provider=self.provider)
        now = self._utc_now()
        usage_day = now.date()
        reserved_tokens = estimate_reservation_tokens(messages, tools, max_tokens)
        daily_limit = self._budgets[model]
        reason: str | None = "request_exceeds_daily_limit"
        if reserved_tokens <= daily_limit:
            try:
                reservation_id, reason = await self._reserve(model, usage_day, daily_limit, reserved_tokens, now)
            except Exception:
                logger.warning("Token quota reservation failed; routing %s to fallback", model, exc_info=True)
                reservation_id, reason = None, "database_error"
            if reservation_id is not None:
                return TokenQuotaRoute(requested_model=model, model=model, provider=self.provider, usage_day=usage_day,
                                       reservation_id=reservation_id, reserved_tokens=reserved_tokens)
        return TokenQuotaRoute(
            requested_model=model, model=self.fallback_model, provider=self.provider,
            reasoning_effort=self.fallback_reasoning_effort, usage_day=usage_day,
            fallback_reason=reason or "daily_limit_reached",
        )

    async def settle(self, route: TokenQuotaRoute, total_tokens: int) -> bool:
        """Replace a reservation with provider-reported total token usage."""
        return await self._finalize(route, _SETTLED, max(0, int(total_tokens)))

    async def release(self, route: TokenQuotaRoute) -> bool:
        """Release a call known to have failed before provider inference began."""
        return await self._finalize(route, _RELEASED, 0)

    async def charge_uncertain(self, route: TokenQuotaRoute) -> bool:
        """Charge the full reservation when provider execution is ambiguous."""
        return await self._finalize(route, _UNCERTAIN, route.reserved_tokens)

    async def mark_exhausted(self, model: str, route: TokenQuotaRoute | None = None) -> bool:
        """Persist a provider-declared daily exhaustion signal.

        When the rejected call has a reservation, it is released in the same transaction because a
        quota rejection is a pre-inference failure.
        """
        if not self.is_limited(model):
            return False
        now = self._utc_now()
        usage_day = route.usage_day if route is not None and route.usage_day is not None else now.date()
        daily_limit = self._budgets[model]

        async def work(session: AsyncSession) -> None:
            counter = await session.get(Counter, self._counter_key(model, usage_day))
            if counter is None:
                session.add(self._new_counter(model, usage_day, daily_limit, now,
                                              provider_exhausted=True, provider_exhausted_at=now))
                await session.flush()
            else:
                counter.daily_limit = daily_limit
                counter.provider_exhausted = True
                counter.provider_exhausted_at = now
                counter.updated_at = now
            if route is not None and route.reservation_id:
                await self._close_reservation(
                    session, route.reservation_id, _PROVIDER_EXHAUSTED, 0, now,
                    Reservation.provider == self.provider, Reservation.model == model,
                    Reservation.usage_day == usage_day,
                )

        try:
            await self._transaction(work)
            return True
        except Exception:
            logger.warning("Could not persist provider quota exhaustion", exc_info=True)
            return False

    async def _reserve(
        self, model: str, usage_day: date, daily_limit: int, reserved_tokens: int, now: datetime,
    ) -> tuple[str | None, str | None]:
        reservation_id = str(uuid4())

        async def work(session: AsyncSession) -> tuple[str | None, str | None]:
            claimed = await session.execute(
                update(Counter)
                .where(
                    Counter.provider == self.provider, Counter.model == model, Counter.usage_day == usage_day,
                    Counter.provider_exhausted.is_(False),
                    Counter.consumed_tokens + Counter.reserved_tokens + reserved_tokens <= daily_limit,
                )
                .values(daily_limit=daily_limit, reserved_tokens=Counter.reserved_tokens + reserved_tokens,
                        updated_at=now)
            )
            if _rowcount(claimed) != 1:
                counter = await session.get(Counter, self._counter_key(model, usage_day))
                if counter is not None:
                    counter.daily_limit = daily_limit
                    counter.updated_at = now
                    return None, "provider_exhausted" if counter.provider_exhausted else "daily_limit_reached"
                session.add(self._new_counter(model, usage_day, daily_limit, now, reserved_tokens=reserved_tokens))
            session.add(Reservation(
                reservation_id=reservation_id, provider=self.provider, model=model, usage_day=usage_day,
                reserved_tokens=reserved_tokens, actual_tokens=None, status=_ACTIVE, created_at=now,
                expires_at=now + self._reservation_ttl, finalized_at=None,
            ))
            await session.flush()
            return reservation_id, None

        return await self._transaction(work)

    async def _finalize(self, route: TokenQuotaRoute, status: str, charged_tokens: int) -> bool:
        if route.reservation_id is None:
            return True
        now = self._utc_now()
        try:
            async with self._session_factory() as session, session.begin():
                return await self._close_reservation(session, route.reservation_id, status, charged_tokens, now)
        except Exception:
            logger.warning("Could not finalize token quota reservation", exc_info=True)
            return False

    async def _close_reservation(
        self, session: AsyncSession, reservation_id: str, status: str, charged_tokens: int, now: datetime,
        *filters: Any,
    ) -> bool:
        """Claim an active reservation once and move its hold into consumed usage.

        Returns False only when the reservation does not exist; an already-finalized one is a no-op.
        """
        reservation = await session.scalar(
            select(Reservation).where(Reservation.reservation_id == reservation_id, *filters).with_for_update()
        )
        if reservation is None:
            return False
        if reservation.status != _ACTIVE:
            return True
        claim = await session.execute(
            update(Reservation)
            .where(Reservation.reservation_id == reservation_id, Reservation.status == _ACTIVE)
            .values(status=status, actual_tokens=charged_tokens, finalized_at=now)
        )
        if _rowcount(claim) != 1:
            return True
        held = reservation.reserved_tokens
        counter_update = await session.execute(
            update(Counter)
            .where(Counter.provider == reservation.provider, Counter.model == reservation.model,
                   Counter.usage_day == reservation.usage_day)
            .values(
                reserved_tokens=case((Counter.reserved_tokens >= held, Counter.reserved_tokens - held), else_=0),
                consumed_tokens=Counter.consumed_tokens + charged_tokens,
                updated_at=now,
            )
        )
        # Exhaustion runs alongside the counter upsert above, so only finalization must verify it.
        if _rowcount(counter_update) != 1 and status != _PROVIDER_EXHAUSTED:
            raise RuntimeError("quota reservation has no daily counter")
        return True

    async def _transaction(self, work: Callable[[AsyncSession], Awaitable[_T]]) -> _T:
        try:
            async with self._session_factory() as session, session.begin():
                return await work(session)
        except IntegrityError:
            pass  # A concurrent first insert won; retry once against the committed row.
        async with self._session_factory() as session, session.begin():
            return await work(session)

    def _counter_key(self, model: str, usage_day: date) -> dict[str, object]:
        return {"provider": self.provider, "model": model, "usage_day": usage_day}

    def _new_counter(self, model: str, usage_day: date, daily_limit: int, now: datetime, **values: Any) -> Counter:
        return Counter(**{
            **self._counter_key(model, usage_day), "daily_limit": daily_limit, "consumed_tokens": 0,
            "reserved_tokens": 0, "provider_exhausted": False, "created_at": now, "updated_at": now, **values,
        })

    def _utc_now(self) -> datetime:
        value = self._now()
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _serialized_bytes(value: object) -> int:
    if value is None or value == () or value == [] or value == {}:
        return 0
    try:
        serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=_json_default)
    except (TypeError, ValueError, OverflowError):
        serialized = repr(value)
    return len(serialized.encode("utf-8", errors="replace"))


def _collection_size(value: object) -> int:
    if value is None:
        return 0
    return len(value) if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)) else 1


def _json_default(value: Any) -> object:
    if hasattr(value, "model_dump"):
        return value.model_dump()
    return vars(value) if hasattr(value, "__dict__") else str(value)


def _rowcount(result: object) -> int:
    return int(getattr(result, "rowcount", -1))
