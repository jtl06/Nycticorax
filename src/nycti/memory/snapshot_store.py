"""Materialized prompt snapshots: scoped reads, refresh and rebuild.

The store only reads and writes ``MemorySnapshot`` rows within the caller's session and never
commits. Opt-in decisions belong to the caller, which passes the enabled owner set explicitly;
guild rebuilds additionally re-check opt-in through a ``UserSettings`` join.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import Memory, MemorySnapshot, UserSettings
from nycti.memory.lifecycle import ACTIVE_MEMORY_STATUS
from nycti.memory.queries import active_rows, newest
from nycti.memory.snapshots import (
    GUILD_SNAPSHOT_SCOPE,
    MAX_GUILD_SNAPSHOT_ITEMS,
    MAX_SNAPSHOT_CANDIDATES,
    MAX_USER_SNAPSHOT_ITEMS,
    USER_SNAPSHOT_SCOPE,
    build_memory_snapshot,
    memory_snapshot_scope_key,
)
from nycti.memory.visibility import GUILD_VISIBLE_MEMORY_SCOPES, MemoryVisibility

_PRIVATE = MemoryVisibility.PRIVATE


@dataclass(frozen=True, slots=True)
class MemorySnapshotBlocks:
    user: str = ""
    guild: str = ""
    source_count: int = 0

    @property
    def rendered(self) -> str:
        sections = [
            f"{label}:\n{text.strip()}"
            for label, text in (("User memory", self.user), ("Server memory", self.guild))
            if text.strip()
        ]
        return "\n\n".join(sections)


class MemorySnapshotStore:
    def __init__(self, *, user_max_chars: int, guild_max_chars: int) -> None:
        self.user_max_chars = user_max_chars
        self.guild_max_chars = guild_max_chars

    async def read(self, session: AsyncSession, *, user_id: int, guild_id: int | None) -> MemorySnapshotBlocks:
        """Load cached blocks; callers must gate on the user's memory opt-in first."""
        # Prefer the guild-scoped user snapshot, falling back to the global (DM) one.
        scoped_key, global_key = (
            memory_snapshot_scope_key(USER_SNAPSHOT_SCOPE, user_id=user_id, guild_id=scope)
            for scope in (guild_id, None)
        )
        guild_key = (
            memory_snapshot_scope_key(GUILD_SNAPSHOT_SCOPE, guild_id=guild_id) if guild_id is not None else None
        )
        keys = tuple(dict.fromkeys(key for key in (scoped_key, global_key, guild_key) if key))
        rows = await session.scalars(select(MemorySnapshot).where(MemorySnapshot.scope_key.in_(keys)))
        snapshots = {snapshot.scope_key: snapshot for snapshot in rows.all()}
        user = snapshots.get(scoped_key) or snapshots.get(global_key)
        guild = snapshots.get(guild_key) if guild_key is not None else None
        return MemorySnapshotBlocks(
            user=user.content_md if user is not None else "",
            guild=guild.content_md if guild is not None else "",
            source_count=sum(snapshot.item_count for snapshot in (user, guild) if snapshot is not None),
        )

    async def reset_user(self, session: AsyncSession, *, user_id: int, enabled: bool, now: datetime) -> None:
        """Drop every cached snapshot for a user after an opt-in change, then rebuild affected scopes."""
        guild_ids = set(await session.scalars(
            select(Memory.guild_id).where(Memory.user_id == user_id, Memory.guild_id.is_not(None)).distinct()
        ))
        await session.execute(delete(MemorySnapshot).where(MemorySnapshot.user_id == user_id))
        users = {(user_id, guild) for guild in (*guild_ids, None)} if enabled else set()
        await self.refresh(session, users, guild_ids, {user_id} if enabled else set(), now)

    async def refresh_all(self, session: AsyncSession, *, enabled: set[int], now: datetime) -> int:
        users: set[tuple[int, int | None]] = set()
        guilds: set[int] = set()
        active = await session.execute(
            select(Memory.user_id, Memory.guild_id, Memory.visibility)
            .where(Memory.status == ACTIVE_MEMORY_STATUS, Memory.user_id.in_(enabled)).distinct()
        )
        for owner, guild, visibility in active:
            if visibility == _PRIVATE:
                users.add((owner, guild))
            elif guild is not None and visibility in GUILD_VISIBLE_MEMORY_SCOPES:
                guilds.add(guild)
        # Include stale scopes so the last deletion or opt-out clears the cached text.
        cached = await session.execute(
            select(MemorySnapshot.scope_type, MemorySnapshot.user_id, MemorySnapshot.guild_id)
        )
        for scope, owner, guild in cached:
            if scope == USER_SNAPSHOT_SCOPE and owner is not None:
                users.add((owner, guild))
            elif scope == GUILD_SNAPSHOT_SCOPE and guild is not None:
                guilds.add(guild)
        await self.refresh(session, users, guilds, enabled, now)
        return len(users) + len(guilds)

    async def refresh(
        self, session: AsyncSession, users: set[tuple[int, int | None]], guilds: set[int],
        enabled: set[int], now: datetime,
    ) -> None:
        """Rebuild the given scopes; user scopes outside ``enabled`` are deleted, not rebuilt."""
        disabled = {owner for owner, _ in users} - enabled
        if disabled:
            await session.execute(delete(MemorySnapshot).where(MemorySnapshot.user_id.in_(disabled)))
        for owner, guild in sorted(users, key=lambda pair: (pair[0], pair[1] or 0)):
            if owner in enabled:
                await self._rebuild(session, owner, guild, now)
        for guild in sorted(guilds):
            await self._rebuild(session, None, guild, now)
        await session.flush()

    async def _rebuild(
        self, session: AsyncSession, user_id: int | None, guild_id: int | None, now: datetime,
    ) -> None:
        private = user_id is not None
        if private:
            scope_type = USER_SNAPSHOT_SCOPE
            candidates = active_rows(
                Memory.user_id == user_id, Memory.visibility == _PRIVATE.value,
                or_(Memory.guild_id.is_(None), Memory.guild_id == guild_id),
            )
        else:
            assert guild_id is not None
            scope_type = GUILD_SNAPSHOT_SCOPE
            candidates = active_rows(
                UserSettings.memory_enabled.is_(True), Memory.guild_id == guild_id,
                Memory.visibility.in_(GUILD_VISIBLE_MEMORY_SCOPES),
            ).join(UserSettings, UserSettings.user_id == Memory.user_id)
        memories = await session.scalars(newest(candidates).limit(MAX_SNAPSHOT_CANDIDATES))
        built = build_memory_snapshot(
            list(memories.all()),
            scope_type=scope_type,
            max_chars=self.user_max_chars if private else self.guild_max_chars,
            max_items=MAX_USER_SNAPSHOT_ITEMS if private else MAX_GUILD_SNAPSHOT_ITEMS,
            now=now,
        )
        key = memory_snapshot_scope_key(scope_type, user_id=user_id, guild_id=guild_id)
        existing = await session.get(MemorySnapshot, key)
        if not built.content_md:
            if existing is not None:
                await session.delete(existing)
            return
        if existing is not None and existing.source_fingerprint == built.fingerprint:
            return
        if existing is None:
            existing = MemorySnapshot(
                scope_key=key, scope_type=scope_type, user_id=user_id, guild_id=guild_id, created_at=now,
            )
            session.add(existing)
        existing.content_md = built.content_md
        existing.source_memory_ids = list(built.source_memory_ids)
        existing.item_count = len(built.source_memory_ids)
        existing.source_fingerprint = built.fingerprint
        existing.updated_at = now
