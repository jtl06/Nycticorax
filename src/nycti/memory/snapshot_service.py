from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import and_, delete, desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import Memory, MemorySnapshot, UserSettings
from nycti.memory.extractor import TICKER_SYMBOL_RE
from nycti.memory.lifecycle import ACTIVE_MEMORY_STATUS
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


MAX_ACTIVE_MARKET_WATCHLIST_SYMBOLS = 24


@dataclass(frozen=True, slots=True)
class MemorySnapshotBlocks:
    user: str = ""
    guild: str = ""
    source_count: int = 0

    @property
    def rendered(self) -> str:
        sections: list[str] = []
        if self.user.strip():
            sections.append(f"User memory:\n{self.user.strip()}")
        if self.guild.strip():
            sections.append(f"Server memory:\n{self.guild.strip()}")
        return "\n\n".join(sections)


@dataclass(frozen=True, slots=True)
class ActiveMarketWatchlist:
    """Typed market preferences that must not compete with prose snapshots."""

    personal: tuple[str, ...] = ()
    shared: tuple[str, ...] = ()

    @property
    def symbols(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.personal, *self.shared)))


class MemorySnapshotMixin:
    async def get_memory_snapshot_blocks(
        self,
        session: AsyncSession,
        *,
        user_id: int,
        guild_id: int | None,
        memory_enabled: bool | None = None,
    ) -> MemorySnapshotBlocks:
        enabled = (
            await self.is_enabled(session, user_id)
            if memory_enabled is None
            else memory_enabled
        )
        if not enabled:
            return MemorySnapshotBlocks()
        scoped_user_key = memory_snapshot_scope_key(
            USER_SNAPSHOT_SCOPE,
            user_id=user_id,
            guild_id=guild_id,
        )
        global_user_key = memory_snapshot_scope_key(
            USER_SNAPSHOT_SCOPE,
            user_id=user_id,
            guild_id=None,
        )
        guild_key = (
            memory_snapshot_scope_key(GUILD_SNAPSHOT_SCOPE, guild_id=guild_id)
            if guild_id is not None
            else None
        )
        snapshot_keys = tuple(
            dict.fromkeys(
                key
                for key in (scoped_user_key, global_user_key, guild_key)
                if key is not None
            )
        )
        snapshots = {
            snapshot.scope_key: snapshot
            for snapshot in (
                await session.scalars(
                    select(MemorySnapshot).where(
                        MemorySnapshot.scope_key.in_(snapshot_keys)
                    )
                )
            ).all()
        }
        user_snapshot = snapshots.get(scoped_user_key)
        if user_snapshot is None and guild_id is not None:
            user_snapshot = snapshots.get(global_user_key)
        guild_snapshot = snapshots.get(guild_key) if guild_key is not None else None
        return MemorySnapshotBlocks(
            user=user_snapshot.content_md if user_snapshot is not None else "",
            guild=guild_snapshot.content_md if guild_snapshot is not None else "",
            source_count=(
                (user_snapshot.item_count if user_snapshot is not None else 0)
                + (guild_snapshot.item_count if guild_snapshot is not None else 0)
            ),
        )

    async def get_active_market_watchlist(
        self,
        session: AsyncSession,
        *,
        user_id: int,
        guild_id: int | None,
        now: datetime | None = None,
        memory_enabled: bool | None = None,
    ) -> ActiveMarketWatchlist:
        enabled = (
            await self.is_enabled(session, user_id)
            if memory_enabled is None
            else memory_enabled
        )
        if not enabled:
            return ActiveMarketWatchlist()
        explicit = await session.scalar(
            select(UserSettings.market_watchlist).where(UserSettings.user_id == user_id)
        )
        if explicit is not None:
            return ActiveMarketWatchlist(personal=tuple(explicit))
        current_time = now or datetime.now(timezone.utc)
        visibility_filter = and_(
            Memory.user_id == user_id,
            Memory.visibility == MemoryVisibility.PRIVATE.value,
            Memory.predicate.like("stock_ticker_interest_%"),
        )
        if guild_id is not None:
            visibility_filter = or_(
                visibility_filter,
                and_(
                    Memory.guild_id == guild_id,
                    Memory.visibility == MemoryVisibility.GUILD_SHARED.value,
                    Memory.predicate.like("shared_market_report_ticker_%"),
                ),
            )
        rows = (
            await session.execute(
                select(
                    Memory.user_id,
                    Memory.visibility,
                    Memory.object_text,
                )
                .join(UserSettings, UserSettings.user_id == Memory.user_id)
                .where(
                    UserSettings.memory_enabled.is_(True),
                    Memory.status == ACTIVE_MEMORY_STATUS,
                    or_(Memory.expires_at.is_(None), Memory.expires_at > current_time),
                    or_(Memory.valid_until.is_(None), Memory.valid_until > current_time),
                    visibility_filter,
                )
                .order_by(desc(Memory.last_confirmed_at), desc(Memory.updated_at))
                .limit(MAX_ACTIVE_MARKET_WATCHLIST_SYMBOLS)
            )
        ).all()
        personal: list[str] = []
        shared: list[str] = []
        for owner_user_id, visibility, object_text in rows:
            symbol = str(object_text or "").strip().removeprefix("$").upper()
            if not TICKER_SYMBOL_RE.fullmatch(symbol):
                continue
            target = (
                personal
                if int(owner_user_id) == user_id
                and visibility == MemoryVisibility.PRIVATE.value
                else shared
            )
            if symbol not in target:
                target.append(symbol)
        return ActiveMarketWatchlist(tuple(personal), tuple(shared))

    async def rebuild_memory_snapshots(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, now: datetime | None = None,
    ) -> MemorySnapshotBlocks:
        await self._refresh_scopes(
            session, {(user_id, guild_id)}, {guild_id} if guild_id is not None else set(),
            {user_id} if await self.is_enabled(session, user_id) else set(), now or datetime.now(timezone.utc),
        )
        return await self.get_memory_snapshot_blocks(session, user_id=user_id, guild_id=guild_id)

    async def refresh_all_memory_snapshots(
        self, session: AsyncSession, *, now: datetime | None = None,
    ) -> int:
        enabled = set(await self.get_enabled_user_ids(session, user_ids=None))
        active = await session.execute(
            select(Memory.user_id, Memory.guild_id, Memory.visibility)
            .where(Memory.status == ACTIVE_MEMORY_STATUS, Memory.user_id.in_(enabled)).distinct()
        )
        users, guilds = set(), set()
        for owner, guild, visibility in active:
            if visibility == MemoryVisibility.PRIVATE:
                users.add((owner, guild))
            elif guild is not None and visibility in GUILD_VISIBLE_MEMORY_SCOPES:
                guilds.add(guild)
        # Include stale scopes so the last deletion or opt-out clears the cached text.
        existing = await session.execute(
            select(MemorySnapshot.scope_type, MemorySnapshot.user_id, MemorySnapshot.guild_id)
        )
        for scope, owner, guild in existing:
            if scope == USER_SNAPSHOT_SCOPE and owner is not None:
                users.add((owner, guild))
            elif scope == GUILD_SNAPSHOT_SCOPE and guild is not None:
                guilds.add(guild)
        await self._refresh_scopes(session, users, guilds, enabled, now or datetime.now(timezone.utc))
        return len(users) + len(guilds)

    async def _refresh_scopes(
        self, session: AsyncSession, users: set[tuple[int, int | None]], guilds: set[int],
        enabled: set[int], now: datetime,
    ) -> None:
        disabled = {owner for owner, _ in users} - enabled
        if disabled:
            await session.execute(delete(MemorySnapshot).where(MemorySnapshot.user_id.in_(disabled)))
        for owner, guild in sorted(users, key=lambda pair: (pair[0], pair[1] or 0)):
            if owner in enabled:
                await self._rebuild_snapshot(session, user_id=owner, guild_id=guild, now=now)
        for guild in sorted(guilds):
            await self._rebuild_snapshot(session, user_id=None, guild_id=guild, now=now)
        await session.flush()

    async def _rebuild_snapshot(
        self, session: AsyncSession, *, user_id: int | None, guild_id: int | None, now: datetime,
    ) -> None:
        if user_id is not None:
            scope_type = USER_SNAPSHOT_SCOPE
            candidates = select(Memory).where(
                Memory.user_id == user_id, Memory.visibility == MemoryVisibility.PRIVATE.value,
                or_(Memory.guild_id.is_(None), Memory.guild_id == guild_id),
            )
        else:
            assert guild_id is not None
            scope_type = GUILD_SNAPSHOT_SCOPE
            candidates = select(Memory).join(UserSettings, UserSettings.user_id == Memory.user_id).where(
                UserSettings.memory_enabled.is_(True), Memory.guild_id == guild_id,
                Memory.visibility.in_(GUILD_VISIBLE_MEMORY_SCOPES),
            )
        memories = await session.scalars(
            candidates.where(Memory.status == ACTIVE_MEMORY_STATUS)
            .order_by(desc(Memory.updated_at), desc(Memory.created_at))
            .limit(MAX_SNAPSHOT_CANDIDATES)
        )
        settings = getattr(self.extractor, "settings", None)
        private = scope_type == USER_SNAPSHOT_SCOPE
        built = build_memory_snapshot(
            list(memories.all()),
            scope_type=scope_type,
            max_chars=(
                getattr(settings, "memory_user_snapshot_max_chars", 2400)
                if private else getattr(settings, "memory_guild_snapshot_max_chars", 2200)
            ),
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
                scope_key=key,
                scope_type=scope_type,
                user_id=user_id,
                guild_id=guild_id,
                created_at=now,
            )
            session.add(existing)
        existing.content_md = built.content_md
        existing.source_memory_ids = list(built.source_memory_ids)
        existing.item_count = len(built.source_memory_ids)
        existing.source_fingerprint = built.fingerprint
        existing.updated_at = now
