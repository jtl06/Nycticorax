"""Resolve market preferences and apply caller-only edits in the caller's transaction."""
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import Memory, UserSettings
from nycti.memory.filtering import PERSONAL_TICKER, SHARED_TICKER, TICKER_SYMBOL_RE
from nycti.memory.queries import MemoryAccess
from nycti.memory.visibility import MemoryVisibility

MAX_WATCHLIST_SYMBOLS = 40
MAX_ACTIVE_MARKET_WATCHLIST_SYMBOLS = 24


def watchlist_order(symbols: Iterable[str]) -> tuple[str, ...]:
    """Order normalized tickers independently of membership, edit history or owner."""
    return tuple(sorted(set(symbols)))


@dataclass(frozen=True, slots=True)
class ActiveMarketWatchlist:
    """Typed market preferences that must not compete with prose snapshots."""

    personal: tuple[str, ...] = ()
    shared: tuple[str, ...] = ()

    @property
    def symbols(self) -> tuple[str, ...]:
        return watchlist_order((*self.personal, *self.shared))


async def resolve_watchlist(
    session: AsyncSession, *, user_id: int, guild_id: int | None,
    explicit: Sequence[str] | None, now: datetime | None = None,
) -> ActiveMarketWatchlist:
    if explicit is not None:
        return ActiveMarketWatchlist(personal=tuple(explicit))
    now = now or datetime.now(timezone.utc)
    private, shared_scope = MemoryVisibility.PRIVATE, MemoryVisibility.GUILD_SHARED
    access = MemoryAccess(user_id, guild_id, frozenset({private, shared_scope}), require_enabled_requester=True)
    stmt = access.current(now, Memory.object_text).where(or_(
        and_(Memory.visibility == private, Memory.predicate.startswith(PERSONAL_TICKER, autoescape=True)),
        and_(Memory.visibility == shared_scope, Memory.predicate.startswith(SHARED_TICKER, autoescape=True)),
    )).order_by(Memory.last_confirmed_at.desc(), Memory.updated_at.desc()).limit(MAX_ACTIVE_MARKET_WATCHLIST_SYMBOLS)
    personal: list[str] = []
    shared: list[str] = []
    for row in await session.execute(stmt):
        scope = access.visible_scope(row, now)
        if scope is None:
            continue
        symbol = (row.object_text or "").strip().removeprefix("$").upper()
        target = personal if scope == private else shared
        if TICKER_SYMBOL_RE.fullmatch(symbol) and symbol not in target:
            target.append(symbol)
    return ActiveMarketWatchlist(tuple(personal), tuple(shared))


class WatchlistError(ValueError):
    """An expected refusal that is safe to return as a tool result."""


async def apply_watchlist_action(
    session: AsyncSession, *, user_id: int, guild_id: int | None, action: str, symbols: tuple[str, ...],
) -> ActiveMarketWatchlist:
    settings = await session.scalar(select(UserSettings).where(
        UserSettings.user_id == user_id, UserSettings.memory_enabled.is_(True),
    ).execution_options(populate_existing=True))
    if settings is None:
        raise WatchlistError("Watchlist storage is disabled. Enable memory with /memory enable:true first.")
    if action in {"add", "remove"}:
        # Shared suggestions belong to the guild, never the seed of a saved personal basket.
        current = await resolve_watchlist(
            session, user_id=user_id, guild_id=None, explicit=settings.market_watchlist,
        )
        if action == "add":
            symbols = tuple(dict.fromkeys((*current.personal, *symbols)))
        else:
            symbols = tuple(symbol for symbol in current.personal if symbol not in symbols)
    elif action not in {"get", "reset", "replace"}:
        raise WatchlistError("Unknown watchlist action.")
    if action != "get":
        if len(symbols) > MAX_WATCHLIST_SYMBOLS:
            raise WatchlistError(f"Watchlist unchanged: at most {MAX_WATCHLIST_SYMBOLS} symbols are supported.")
        settings.market_watchlist = None if action == "reset" else list(symbols)
        await session.flush()
    return await resolve_watchlist(
        session, user_id=user_id, guild_id=guild_id, explicit=settings.market_watchlist,
    )
