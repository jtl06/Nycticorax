"""The one memory candidate policy: access pools, validity windows and the post-load gate.

SQL narrows candidates per access pool; ``MemoryAccess.admits`` re-applies the same access and
validity rules in Python, so a broadened query can never widen what a requester sees.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from nycti.db.models import Memory, UserSettings
from nycti.memory.filtering import contains_sensitive_pattern, tokenize
from nycti.memory.lifecycle import (
    ACTIVE_MEMORY_STATUS,
    HISTORY_STATUSES,
    MemoryKind,
    active_memory_fields,
    memory_is_recallable,
    normalize_predicate,
)
from nycti.memory.visibility import (
    GUILD_VISIBLE_MEMORY_SCOPES,
    MemoryVisibility,
    can_read_memory,
    normalize_memory_visibility,
)

MAX_CANDIDATES_PER_POOL = 300
_PRIVATE = MemoryVisibility.PRIVATE


def unexpired(now: datetime) -> Any:
    """Neither ``expires_at`` nor ``valid_until`` has passed (NULL means open-ended)."""
    return and_(
        or_(Memory.expires_at.is_(None), Memory.expires_at > now),
        or_(Memory.valid_until.is_(None), Memory.valid_until > now),
    )


def window_open(now: datetime) -> Any:
    return and_(or_(Memory.valid_from.is_(None), Memory.valid_from <= now), unexpired(now))


def valid_at(now: datetime) -> Any:
    return and_(Memory.status == ACTIVE_MEMORY_STATUS, window_open(now))


def _historical(now: datetime) -> Any:
    """A closed validity window is the point of history. Explicit expiry still applies."""
    return and_(
        Memory.status.in_(HISTORY_STATUSES),
        or_(Memory.valid_from.is_(None), Memory.valid_from <= now),
        or_(Memory.expires_at.is_(None), Memory.expires_at > now),
    )


def active_rows(*clauses: Any) -> Any:
    return select(Memory).where(Memory.status == ACTIVE_MEMORY_STATUS, *clauses)


def newest(stmt: Any) -> Any:
    return stmt.order_by(desc(Memory.updated_at), desc(Memory.created_at))


def opted_in(stmt: Any) -> Any:
    """Keep only rows whose owner currently has memory enabled."""
    return stmt.join(UserSettings, UserSettings.user_id == Memory.user_id).where(
        UserSettings.memory_enabled.is_(True)
    )


def owner_scope(user_id: int, guild_id: int | None, visibility: MemoryVisibility, kind: MemoryKind) -> list[Any]:
    """One owner's rows of a kind; shared scopes are guild-bound."""
    clauses: list[Any] = [
        Memory.user_id == user_id,
        Memory.visibility == visibility.value,
        Memory.memory_kind == kind.value,
    ]
    if visibility is not MemoryVisibility.PRIVATE:
        clauses.append(Memory.guild_id == guild_id)
    return clauses


@dataclass(frozen=True, slots=True)
class MemoryAccess:
    """Who is reading (``requester_user_id=None`` for a guild-wide view) and what they may see."""

    requester_user_id: int | None
    guild_id: int | None
    scopes: frozenset[MemoryVisibility] = frozenset(MemoryVisibility)
    owners: tuple[int, ...] | None = None
    # Prompt snapshots show private rows from DMs or this guild only; recall reads all of them.
    private_guild_bound: bool = False

    def pools(self) -> list[Any]:
        """One predicate per access pool, so a busy guild cannot crowd out the requester's rows."""
        if self.owners == ():
            return []
        pools: list[Any] = []
        requester = self.requester_user_id
        if _PRIVATE in self.scopes and requester is not None and (self.owners is None or requester in self.owners):
            private = [Memory.visibility == _PRIVATE.value, Memory.user_id == requester]
            if self.private_guild_bound:
                private.append(or_(Memory.guild_id.is_(None), Memory.guild_id == self.guild_id))
            pools.append(and_(*private))
        shared = sorted(scope.value for scope in self.scopes & GUILD_VISIBLE_MEMORY_SCOPES)
        if self.guild_id is not None and shared:
            clauses = [Memory.guild_id == self.guild_id, Memory.visibility.in_(shared)]
            if self.owners is not None:
                clauses.append(Memory.user_id.in_(self.owners))
            pools.append(and_(*clauses))
        return pools

    def admits(self, memory: Any, now: datetime, *, include_history: bool = False) -> bool:
        """Python mirror of ``pools`` and ``valid_at``; unknown values fail closed."""
        try:
            visibility = normalize_memory_visibility(memory.visibility)
        except ValueError:
            return False
        if visibility not in self.scopes or (self.owners is not None and memory.user_id not in self.owners):
            return False
        if visibility is _PRIVATE and self.private_guild_bound and memory.guild_id not in (None, self.guild_id):
            return False
        if not can_read_memory(
            visibility=visibility, owner_user_id=memory.user_id, memory_guild_id=memory.guild_id,
            requester_user_id=self.requester_user_id, requester_guild_id=self.guild_id,
        ):
            return False
        return memory_is_recallable(memory, now=now, include_history=include_history)


async def load_candidates(
    session: AsyncSession, access: MemoryAccess, now: datetime, *, include_history: bool = False,
    include_embeddings: bool = True,
) -> list[Memory]:
    """User and guild pools are disjoint. Never load vectors when ranking is lexical only."""
    found: list[Memory] = []
    stmt = opted_in(select(Memory)).options(defer(Memory.source_excerpt))
    if not include_embeddings:
        stmt = stmt.options(defer(Memory.embedding))
    # A history question must not push current facts out of the compact prompt.
    current = stmt.where(valid_at(now)).order_by(
        (Memory.category == "identity").desc(), Memory.updated_at.desc(), Memory.id.desc(),
    )
    windows = [current]
    if include_history:
        windows.append(newest(stmt.where(_historical(now))))
    for pool in access.pools():
        for window in windows:
            rows = await session.scalars(window.where(pool).limit(MAX_CANDIDATES_PER_POOL))
            found.extend(row for row in rows if access.admits(row, now, include_history=include_history)
                         and not contains_sensitive_pattern(row.summary))
    return _current_lore(found)


def _current_lore(rows: list[Memory]) -> list[Memory]:
    """Resolve specific shared conventions without ever editing another contributor's rows."""
    latest: dict[tuple[int, str], Memory] = {}
    hidden: set[int] = set()
    for row in rows:
        if (row.visibility != MemoryVisibility.LORE or row.memory_kind != MemoryKind.LORE
                or row.status != ACTIVE_MEMORY_STATUS or row.guild_id is None or not row.predicate
                or row.subject_key != f"guild:{row.guild_id}"
                or row.predicate in {"general_fact", "lore", "inside_joke", "catchphrase", "server_convention"}):
            continue
        key = row.guild_id, row.predicate
        previous = latest.get(key)
        if previous is not None:
            # updated_at also changes on retrieval. Only statements establish recency.
            if (row.last_confirmed_at or row.created_at, row.id) <= (
                previous.last_confirmed_at or previous.created_at, previous.id
            ):
                hidden.add(row.id)
                continue
            hidden.add(previous.id)
        latest[key] = row
    return [row for row in rows if row.id not in hidden] if hidden else rows


def current_values(now: datetime, *columns: Any) -> Any:
    """Read selected fields only from active rows whose owners still opt in."""
    return opted_in(select(*columns)).where(valid_at(now))


async def load_extraction_keys(
    session: AsyncSession, *, user_id: int, guild_id: int | None, message: str, now: datetime,
) -> tuple[str, ...]:
    """Only current private and lore keys, never values or sensitive identifiers."""
    access = MemoryAccess(user_id, guild_id, frozenset({_PRIVATE, MemoryVisibility.LORE}), private_guild_bound=True)
    stmt = current_values(now, Memory.visibility, Memory.predicate).where(
        or_(*access.pools()), Memory.memory_kind.in_([MemoryKind.FACT, MemoryKind.LORE]),
    ).order_by(Memory.last_confirmed_at.desc(), Memory.id.desc()).limit(64)
    keys = dict.fromkeys(
        f"{scope}:{key}" for scope, key in await session.execute(stmt)
        if key and not key.startswith(("legacy_", "stock_ticker_interest_", "emoji_meaning_"))
        and key == normalize_predicate(key, fallback="") and not contains_sensitive_pattern(key.replace("_", " "))
    )
    words = set(tokenize(message))
    return tuple(sorted(keys, key=lambda key: -len(words.intersection(tokenize(key))))[:8])


async def insert_memory(session: AsyncSession, now: datetime, **fields: Any) -> Memory:
    memory = Memory(**active_memory_fields(now, **fields))
    session.add(memory)
    await session.flush()
    return memory
