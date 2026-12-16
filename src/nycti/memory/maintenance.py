from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, load_only

from nycti.db.models import MemberAlias, MemberIdentity, Memory, UserSettings
from nycti.memory.extractor import TICKER_SYMBOL_RE, ticker_fact
from nycti.memory.filtering import (
    contains_sensitive_pattern,
    is_legacy_market_configuration,
)
from nycti.memory.lifecycle import (
    ACTIVE_MEMORY_STATUS,
    MemoryKind,
    MemoryStatus,
    active_memory_fields,
    build_subject_key,
    close_memory,
    memory_is_recallable,
    normalize_predicate,
)
from nycti.memory.profile import strip_sensitive_profile_lines
from nycti.memory.writes import invalidate_derivatives
from nycti.memory.visibility import MemoryVisibility, normalize_memory_visibility


LEGACY_SHARED_MARKET_PREFIX = "shared_market_configuration_"
SHARED_MARKET_TICKER_PREFIX = "shared_market_report_ticker_"
PERSONAL_MARKET_TICKER_PREFIX = "stock_ticker_interest_"
_TICKER_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(?P<dollar>\$?)(?P<symbol>[A-Za-z][A-Za-z0-9.-]{0,8})(?![A-Za-z0-9])")
_MARKET_SCOPE_RE = re.compile(
    r"\b(?:market|markets|stock|stocks|ticker|tickers|watchlist|report|reports|queries)\b",
    re.IGNORECASE,
)
_TICKER_STOPWORDS = frozenset("AI API CEO ETF FUTURE INCLUDE MARKET REPORT STOCK TICKER USD".split())


def stale_memories(
    now: datetime, *, durable_multiplier: int, never_retrieved_days: int, stale_retrieved_days: int,
) -> Any:
    """Closed rows age from their last change. Durable active facts get a longer window."""
    activity = func.coalesce(Memory.last_confirmed_at, Memory.updated_at, Memory.created_at)
    never = timedelta(days=max(never_retrieved_days, 1))
    stale = timedelta(days=max(stale_retrieved_days, 1))

    def aged_out(multiplier: int) -> Any:
        cutoff = now - stale * multiplier
        return or_(
            and_(Memory.times_retrieved <= 0, Memory.last_retrieved_at.is_(None), activity < now - never * multiplier),
            and_(Memory.last_retrieved_at.is_not(None), Memory.last_retrieved_at < cutoff, activity < cutoff),
        )

    durable = or_(
        and_(Memory.memory_kind.in_([MemoryKind.FACT, MemoryKind.LORE, MemoryKind.SUMMARY]),
             Memory.category.not_in(["plan", "routine"])),
        func.coalesce(Memory.reinforcement_count, 1) >= 2,
    )
    return or_(
        and_(Memory.status != ACTIVE_MEMORY_STATUS, func.coalesce(Memory.updated_at, Memory.created_at) < now - stale),
        and_(Memory.status == ACTIVE_MEMORY_STATUS, or_(
            and_(durable, aged_out(durable_multiplier)),
            and_(~durable, aged_out(1)),
        )),
    )


async def scrub_sensitive_memory(session: AsyncSession, now: datetime) -> dict[str, int]:
    """Reapply the current privacy filter without reading embeddings or reclassifying visibility."""
    sensitive: list[Memory] = []
    removed = 0
    rows = await session.stream_scalars(select(Memory).options(
        load_only(Memory.user_id, Memory.summary, Memory.source_excerpt, Memory.object_text)
    ).execution_options(yield_per=200))
    async for row in rows:
        if contains_sensitive_pattern(f"{row.summary}\n{row.source_excerpt or ''}\n{row.object_text or ''}"):
            sensitive.append(row)
    for row in sensitive:
        await invalidate_derivatives(session, row, now, forget=True)
        await session.delete(row)
    profiles = select(UserSettings).options(load_only(UserSettings.personal_profile_md)).where(
        UserSettings.personal_profile_md != ""
    )
    for settings in await session.scalars(profiles):
        existing = settings.personal_profile_md
        cleaned = strip_sensitive_profile_lines(existing)
        if cleaned != existing:
            removed += max(1, len(existing.splitlines()) - len(cleaned.splitlines()))
            settings.personal_profile_md = cleaned
    await session.flush()
    return {"sensitive_memories_deleted": len(sensitive), "sensitive_profile_lines_deleted": removed}


@dataclass(frozen=True, slots=True)
class MemoryMaintenanceResult:
    sensitive_memories_deleted: int = 0
    sensitive_profile_lines_deleted: int = 0
    legacy_memories_normalized: int = 0
    watchlist_symbols_migrated: int = 0
    legacy_market_configurations_retired: int = 0


async def repair_memory_store(
    session: AsyncSession,
    *,
    now: datetime,
) -> MemoryMaintenanceResult:
    """One-time upgrade of legacy memories; never reinterpret a typed private watchlist."""
    scrubbed = await scrub_sensitive_memory(session, now)
    normalized_memories = 0
    migrated_watchlist_symbols = retired_market_configurations = 0
    memories = list(await session.scalars(
        select(Memory).where(Memory.status == ACTIVE_MEMORY_STATUS).options(defer(Memory.embedding))
    ))
    legacy: list[Memory] = []
    for memory in memories:
        try:
            visibility = normalize_memory_visibility(memory.visibility)
        except ValueError:
            # A malformed scope is not evidence of an old shared setting.
            visibility = MemoryVisibility.PRIVATE
            legacy_market = False
        else:
            legacy_market = (
                not (memory.predicate or "").strip() and not memory.subject_key
                and visibility in (MemoryVisibility.PRIVATE, MemoryVisibility.GUILD_SHARED)
                and is_legacy_market_configuration(
                    summary=memory.summary, source_excerpt=memory.source_excerpt or "", tags=memory.tags,
                )
            )
        memory.visibility = visibility.value
        try:
            kind = MemoryKind(memory.memory_kind)
        except ValueError:
            kind = MemoryKind.LORE if memory.category == "lore" else MemoryKind.FACT
            memory.memory_kind = kind.value
        memory.subject_key = build_subject_key(
            user_id=memory.user_id, guild_id=memory.guild_id, kind=kind, visibility=visibility.value,
        )
        if not (memory.predicate or "").strip():
            memory.predicate = normalize_predicate(None, fallback=f"legacy_{memory.category}_{memory.id}")
        if not (memory.object_text or "").strip():
            memory.object_text = memory.summary[:320]
        memory.valid_from = memory.valid_from or memory.created_at
        memory.last_confirmed_at = memory.last_confirmed_at or memory.created_at
        if session.is_modified(memory):
            memory.updated_at = now
            normalized_memories += 1
        shared_setting = (visibility is MemoryVisibility.GUILD_SHARED
                          and (memory.predicate or "").startswith(LEGACY_SHARED_MARKET_PREFIX))
        if ((legacy_market or shared_setting) and memory.guild_id is not None
                and kind is MemoryKind.FACT and memory_is_recallable(memory, now=now)):
            legacy.append(memory)

    member_tokens_by_guild = await _member_tokens_by_guild(session) if legacy else {}
    known_symbols_by_guild = _known_ticker_symbols(memories)
    # Dedupe shared settings in their guild and personal settings only within their owner.
    existing = {
        (m.visibility, m.user_id if m.visibility == "private" else m.guild_id, m.object_text.strip().upper())
        for m in memories if m.object_text and memory_is_recallable(m, now=now)
        and (m.predicate or "").startswith((PERSONAL_MARKET_TICKER_PREFIX, SHARED_MARKET_TICKER_PREFIX))
    }
    for memory in legacy:
        assert memory.guild_id is not None
        guild_id = memory.guild_id
        symbols = _legacy_market_symbols(
            memory,
            known_symbols=known_symbols_by_guild.get(guild_id, set()),
            member_tokens=member_tokens_by_guild.get(guild_id, set()),
        )
        shared = memory.visibility == MemoryVisibility.GUILD_SHARED
        for symbol in symbols:
            identity = (memory.visibility, guild_id if shared else memory.user_id, symbol)
            if identity in existing or not TICKER_SYMBOL_RE.fullmatch(symbol):
                continue
            predicate, summary = ticker_fact(symbol, shared=shared)
            session.add(Memory(**active_memory_fields(
                now,
                guild_id=guild_id,
                channel_id=memory.channel_id,
                user_id=memory.user_id,
                source_message_id=memory.source_message_id,
                visibility=memory.visibility, subject_key=memory.subject_key, category="preference",
                memory_kind=MemoryKind.FACT.value, predicate=predicate, object_text=symbol, summary=summary,
                tags=["stock", "ticker", "shared_watchlist" if shared else "watchlist", symbol.casefold()],
                expires_at=memory.expires_at, valid_until=memory.valid_until,
                confidence=memory.confidence,
                reinforcement_count=max(memory.reinforcement_count or 1, 1),
                related_entities=[symbol.casefold()],
                valid_from=memory.valid_from or memory.created_at,
                last_confirmed_at=memory.last_confirmed_at or memory.created_at,
            )))
            existing.add(identity)
            known_symbols_by_guild.setdefault(guild_id, set()).add(symbol)
            migrated_watchlist_symbols += 1
        close_memory(memory, MemoryStatus.CONSOLIDATED, now)
        retired_market_configurations += 1

    await session.flush()
    return MemoryMaintenanceResult(
        **scrubbed,
        legacy_memories_normalized=normalized_memories,
        watchlist_symbols_migrated=migrated_watchlist_symbols,
        legacy_market_configurations_retired=retired_market_configurations,
    )


async def _member_tokens_by_guild(session: AsyncSession) -> dict[int, set[str]]:
    by_guild: dict[int, set[str]] = {}
    for query in (
        select(MemberAlias.guild_id, MemberAlias.alias),
        select(MemberIdentity.guild_id, MemberIdentity.username, MemberIdentity.global_name, MemberIdentity.display_name),
    ):
        for guild_id, *values in await session.execute(query):
            tokens = by_guild.setdefault(guild_id, set())
            for value in values:
                tokens.update(token.upper() for token in re.findall(r"[A-Za-z][A-Za-z0-9]{1,15}", value or ""))
    return by_guild


def _known_ticker_symbols(memories: list[Memory]) -> dict[int, set[str]]:
    by_guild: dict[int, set[str]] = {}
    for memory in memories:
        if memory.guild_id is None or memory.status != ACTIVE_MEMORY_STATUS:
            continue
        predicate = str(memory.predicate or "")
        if not predicate.startswith(
            (PERSONAL_MARKET_TICKER_PREFIX, SHARED_MARKET_TICKER_PREFIX)
        ):
            continue
        symbol = str(memory.object_text or "").strip().removeprefix("$").upper()
        if symbol:
            by_guild.setdefault(int(memory.guild_id), set()).add(symbol)
    return by_guild


def _legacy_market_symbols(
    memory: Memory,
    *,
    known_symbols: set[str],
    member_tokens: set[str],
) -> tuple[str, ...]:
    source = str(memory.source_excerpt or "")
    combined = f"{memory.summary}\n{source}"
    source_has_market_scope = _MARKET_SCOPE_RE.search(source) is not None
    symbols: list[str] = []
    for match in _TICKER_TOKEN_RE.finditer(combined):
        raw = match.group("symbol")
        symbol = raw.upper()
        explicit_dollar = bool(match.group("dollar"))
        if symbol in _TICKER_STOPWORDS:
            continue
        if not explicit_dollar and not raw.isupper() and symbol not in known_symbols:
            continue
        if _matches_member_token(symbol, member_tokens) and not re.search(
            rf"(?<![A-Za-z0-9])\${re.escape(symbol)}(?![A-Za-z0-9])",
            source,
            re.IGNORECASE,
        ):
            continue
        resolved = _resolve_known_symbol(symbol, known_symbols)
        if (
            resolved not in known_symbols
            and not explicit_dollar
            and not source_has_market_scope
        ):
            continue
        if resolved not in symbols:
            symbols.append(resolved)
    return tuple(symbols[:12])


def _matches_member_token(symbol: str, member_tokens: set[str]) -> bool:
    return any(re.fullmatch(rf"{re.escape(symbol)}\d*", token) for token in member_tokens)


def _resolve_known_symbol(symbol: str, known_symbols: set[str]) -> str:
    if symbol in known_symbols:
        return symbol
    candidates = [
        known
        for known in known_symbols
        if _is_single_adjacent_transposition(symbol, known)
    ]
    return candidates[0] if len(candidates) == 1 else symbol


def _is_single_adjacent_transposition(left: str, right: str) -> bool:
    if len(left) != len(right) or left == right:
        return False
    differences = [index for index, pair in enumerate(zip(left, right)) if pair[0] != pair[1]]
    return bool(
        len(differences) == 2
        and differences[1] == differences[0] + 1
        and left[differences[0]] == right[differences[1]]
        and left[differences[1]] == right[differences[0]]
    )
