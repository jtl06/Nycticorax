"""The one memory candidate policy: access pools, validity windows and the post-load gate.

SQL narrows candidates per access pool; ``MemoryAccess.visible_scope`` re-applies the same access and
validity rules in Python, so a broadened query can never widen what a requester sees.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Row, and_, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from nycti.db.models import Memory, UserSettings
from nycti.memory.filtering import PERSONAL_TICKER, RESPONSE_STYLE, contains_sensitive_pattern, tokenize
from nycti.memory.lifecycle import (
    HISTORY_STATUSES,
    MemoryKind,
    MemoryStatus,
    memory_is_recallable,
    normalize_predicate,
)
from nycti.memory.profile import ENABLED_USERS
from nycti.memory.visibility import (
    GUILD_VISIBLE_MEMORY_SCOPES,
    MemoryVisibility,
    normalize_memory_visibility,
)

MAX_CANDIDATES_PER_POOL = 300
_PRIVATE = MemoryVisibility.PRIVATE
_TOPICS = ("project", "plan")


def _working_topic(row: Memory | Row[Any]) -> bool:
    return row.memory_kind == MemoryKind.WORKING and row.category in _TOPICS


def unexpired(now: datetime, *, history: bool = False) -> Any:
    ttl = or_(Memory.expires_at.is_(None), Memory.expires_at > now)
    return ttl if history else and_(ttl, or_(Memory.valid_until.is_(None), Memory.valid_until > now))


def valid_at(now: datetime, *, history: bool = False) -> Any:
    """Historical rows are closed by definition; start and explicit expiry still apply."""
    return and_(
        or_(Memory.valid_from.is_(None), Memory.valid_from <= now),
        unexpired(now, history=history),
        Memory.status.in_(HISTORY_STATUSES) if history else Memory.status == MemoryStatus.ACTIVE,
    )


def opted_in(stmt: Any) -> Any:
    return stmt.join(UserSettings, UserSettings.user_id == Memory.user_id).where(UserSettings.memory_enabled.is_(True))


def current_values(now: datetime, *columns: Any) -> Any:
    return opted_in(select(*columns)).where(valid_at(now))


async def write_targets(
    session: AsyncSession, incoming: Memory, now: datetime, *, retract: bool,
) -> tuple[Memory | None, Memory | None]:
    """Newest active key and possible same-summary twin, scoped to one author even for lore."""
    key = and_(Memory.subject_key == incoming.subject_key, Memory.predicate == incoming.predicate)
    summary = incoming.summary.lower()
    # Each style dimension has one current value, even across temporary and durable edits.
    if incoming.predicate in RESPONSE_STYLE:
        match = and_(key, Memory.memory_kind.in_([MemoryKind.FACT, MemoryKind.WORKING]))
    else:
        match = and_(Memory.memory_kind == incoming.memory_kind,
                     key if retract else or_(key, func.lower(Memory.summary) == summary))
    stmt = select(Memory).where(
        valid_at(now), Memory.user_id == incoming.user_id, Memory.visibility == incoming.visibility, match,
    )
    if incoming.visibility != _PRIVATE or _working_topic(incoming):
        stmt = stmt.where(Memory.guild_id == incoming.guild_id)
    rows = (await session.scalars(stmt.order_by(Memory.updated_at.desc(), Memory.created_at.desc()))).all()
    current = next((r for r in rows if r.subject_key == incoming.subject_key and r.predicate == incoming.predicate), None)
    twin = next((r for r in rows if not retract and r is not current
                 and r.predicate not in RESPONSE_STYLE and r.summary.lower() == summary), None)
    return current, twin


@dataclass(frozen=True, slots=True)
class MemoryAccess:
    """Who is reading (``requester_user_id=None`` for a guild-wide view) and what they may see."""

    requester_user_id: int | None
    guild_id: int | None
    scopes: frozenset[MemoryVisibility] = frozenset(MemoryVisibility)
    owners: tuple[int, ...] | None = None
    # Private preferences can travel. Temporary conversations never cross server/DM boundaries.
    private_guild_bound: bool = False
    # Direct low-level retrieval can inspect shared rows without a caller profile.
    require_enabled_requester: bool = False

    def pools(self) -> list[Any]:
        """One predicate per access pool, so a busy guild cannot crowd out the requester's rows."""
        if self.owners == ():
            return []
        pools: list[Any] = []
        requester = self.requester_user_id
        if _PRIVATE in self.scopes and requester is not None and (self.owners is None or requester in self.owners):
            private = [
                Memory.visibility == _PRIVATE.value, Memory.user_id == requester,
                or_(Memory.memory_kind != MemoryKind.WORKING, Memory.category.not_in(_TOPICS),
                    Memory.guild_id == self.guild_id),
            ]
            if self.private_guild_bound:
                private.append(or_(Memory.guild_id.is_(None), Memory.guild_id == self.guild_id))
            pools.append(and_(*private))
        shared = sorted(scope.value for scope in self.scopes & GUILD_VISIBLE_MEMORY_SCOPES)
        if self.guild_id is not None and shared:
            clauses = [Memory.guild_id == self.guild_id, Memory.visibility.in_(shared)]
            if self.require_enabled_requester:
                # opted_in already checks the requester on private rows, but only the author on shared rows.
                clauses.append(ENABLED_USERS.where(UserSettings.user_id == requester).exists())
            if self.owners is not None:
                clauses.append(Memory.user_id.in_(self.owners))
            pools.append(and_(*clauses))
        return pools

    def current(self, now: datetime, *columns: Any) -> Any:
        """Small projections for watchlists and correction hints include every post-load gate field."""
        # Read columns, not identity-mapped objects retained across earlier transactions.
        return current_values(
            now,
            Memory.user_id, Memory.guild_id, Memory.visibility, Memory.status, Memory.valid_from,
            Memory.valid_until, Memory.expires_at, Memory.predicate, Memory.memory_kind, Memory.category, *columns,
        ).where(or_(false(), *self.pools()))

    def visible_scope(
        self, memory: Memory | Row[Any], now: datetime, *, include_history: bool = False,
    ) -> MemoryVisibility | None:
        """Independent of the SQL predicates above. An unknown scope grants nothing."""
        try:
            scope = normalize_memory_visibility(memory.visibility)
        except ValueError:
            return None
        if scope not in self.scopes or (self.owners is not None and memory.user_id not in self.owners):
            return None
        if scope is _PRIVATE:
            if self.requester_user_id is None or memory.user_id != self.requester_user_id:
                return None
            if _working_topic(memory) and memory.guild_id != self.guild_id:
                return None
            if self.private_guild_bound and memory.guild_id not in (None, self.guild_id):
                return None
        elif scope not in GUILD_VISIBLE_MEMORY_SCOPES or self.guild_id is None or memory.guild_id != self.guild_id:
            return None
        return scope if memory_is_recallable(memory, now=now, include_history=include_history) else None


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
        windows.append(stmt.where(valid_at(now, history=True)).order_by(Memory.updated_at.desc(), Memory.created_at.desc()))
    for pool in access.pools():
        for window in windows:
            rows = await session.scalars(window.where(pool).limit(MAX_CANDIDATES_PER_POOL))
            found.extend(row for row in rows if access.visible_scope(row, now, include_history=include_history)
                         and not contains_sensitive_pattern(row.summary))
    return _current_lore(found)


def _current_lore(rows: list[Memory]) -> list[Memory]:
    """Resolve specific shared conventions without ever editing another contributor's rows."""
    latest: dict[tuple[int, str], Memory] = {}
    hidden: set[int] = set()
    for row in rows:
        if (row.visibility != MemoryVisibility.LORE or row.memory_kind != MemoryKind.LORE
                or row.status != MemoryStatus.ACTIVE or row.guild_id is None or not row.predicate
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


async def load_extraction_keys(
    session: AsyncSession, *, user_id: int, guild_id: int | None, message: str, now: datetime,
) -> tuple[str, ...]:
    """Only current private and lore keys, never values or sensitive identifiers."""
    access = MemoryAccess(user_id, guild_id, frozenset({_PRIVATE, MemoryVisibility.LORE}), private_guild_bound=True)
    stmt = access.current(now).where(
        Memory.memory_kind.in_([MemoryKind.FACT, MemoryKind.LORE, MemoryKind.WORKING]),
    ).order_by(Memory.last_confirmed_at.desc(), Memory.id.desc()).limit(64)
    keys = dict.fromkeys(
        f"{scope}:{key}" for row in await session.execute(stmt)
        if (scope := access.visible_scope(row, now)) and (key := row.predicate)
        and not key.startswith(("legacy_", PERSONAL_TICKER, "emoji_meaning_"))
        and key == normalize_predicate(key, fallback="") and not contains_sensitive_pattern(key.replace("_", " "))
    )
    words = set(tokenize(message))
    return tuple(sorted(keys, key=lambda key: -len(words.intersection(tokenize(key))))[:8])
