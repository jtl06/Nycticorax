"""Resolve market preferences and apply caller-only edits in the caller's transaction."""
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import and_, desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import Memory, UserSettings
from nycti.memory.extractor import TICKER_SYMBOL_RE
from nycti.memory.lifecycle import ACTIVE_MEMORY_STATUS
from nycti.memory.queries import window_open
from nycti.memory.visibility import MemoryVisibility

MAX_WATCHLIST_SYMBOLS = 40
MAX_ACTIVE_MARKET_WATCHLIST_SYMBOLS = 24


@dataclass(frozen=True, slots=True)
class ActiveMarketWatchlist:
    """Typed market preferences that must not compete with prose snapshots."""

    personal: tuple[str, ...] = ()
    shared: tuple[str, ...] = ()

    @property
    def symbols(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.personal, *self.shared)))


async def resolve_watchlist(
    session: AsyncSession, *, user_id: int, guild_id: int | None,
    explicit: list[str] | None, now: datetime | None = None,
) -> ActiveMarketWatchlist:
    if explicit is not None:
        return ActiveMarketWatchlist(personal=tuple(explicit))
    current_time = now or datetime.now(timezone.utc)
    owned = and_(
        Memory.user_id == user_id,
        Memory.visibility == MemoryVisibility.PRIVATE.value,
        Memory.predicate.like("stock_ticker_interest_%"),
    )
    visible = owned if guild_id is None else or_(owned, and_(
        Memory.guild_id == guild_id,
        Memory.visibility == MemoryVisibility.GUILD_SHARED.value,
        Memory.predicate.like("shared_market_report_ticker_%"),
    ))
    rows = (await session.execute(
        select(Memory.user_id, Memory.visibility, Memory.object_text)
        .join(UserSettings, UserSettings.user_id == Memory.user_id)
        .where(
            UserSettings.memory_enabled.is_(True),
            Memory.status == ACTIVE_MEMORY_STATUS,
            window_open(current_time),
            visible,
        )
        .order_by(desc(Memory.last_confirmed_at), desc(Memory.updated_at))
        .limit(MAX_ACTIVE_MARKET_WATCHLIST_SYMBOLS)
    )).all()
    personal: list[str] = []
    shared: list[str] = []
    for owner_user_id, visibility, object_text in rows:
        symbol = str(object_text or "").strip().removeprefix("$").upper()
        if not TICKER_SYMBOL_RE.fullmatch(symbol):
            continue
        mine = int(owner_user_id) == user_id and visibility == MemoryVisibility.PRIVATE.value
        target = personal if mine else shared
        if symbol not in target:
            target.append(symbol)
    return ActiveMarketWatchlist(tuple(personal), tuple(shared))


class WatchlistError(ValueError):
    """An expected refusal that is safe to return as a tool result."""


async def apply_watchlist_action(
    session: AsyncSession, *, user_id: int, guild_id: int | None, action: str, symbols: tuple[str, ...],
) -> ActiveMarketWatchlist:
    settings = await session.scalar(select(UserSettings).where(UserSettings.user_id == user_id).with_for_update())
    if settings is None or not settings.memory_enabled:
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
