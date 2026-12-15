"""Memory lifecycle service: opt-in settings, recall, writes and snapshots.

Every method takes the caller's session and only flushes; callers own commit boundaries.
Provider calls (``generate_*``) never touch a session, and every write re-checks opt-in
and row state so work planned in one transaction cannot apply stale decisions in another.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, delete, desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import Memory, MemorySnapshot, UserSettings
from nycti.memory.consolidation import MemoryConsolidator
from nycti.llm.client import LLMResult, OpenAIClient
from nycti.llm.types import EmbeddingResult
from nycti.memory.extractor import (
    MemoryCandidate,
    MemoryExtractor,
)
from nycti.memory.filtering import contains_sensitive_pattern
from nycti.memory.lifecycle import (
    ACTIVE_MEMORY_STATUS,
    MemoryKind,
    MemoryOperation,
    MemoryStatus,
    build_memory_retrieval_plan,
    build_subject_key,
    close_memory,
    coerce_enum,
)
from nycti.memory.profile import (
    clean_profile_markdown,
    strip_noncaller_profile_lines,
    strip_sensitive_profile_lines,
)
from nycti.memory.queries import active_rows, insert_memory, newest, owner_scope, window_open
from nycti.memory.watchlists import ActiveMarketWatchlist, resolve_watchlist
from nycti.memory.retriever import MemoryRetriever, normalize_visibility_scopes
from nycti.memory.snapshots import (
    GUILD_SNAPSHOT_SCOPE,
    MAX_GUILD_SNAPSHOT_ITEMS,
    MAX_SNAPSHOT_CANDIDATES,
    MAX_USER_SNAPSHOT_ITEMS,
    USER_SNAPSHOT_SCOPE,
    build_memory_snapshot,
    memory_snapshot_scope_key,
)
from nycti.memory.visibility import (
    GUILD_VISIBLE_MEMORY_SCOPES,
    MemoryVisibility,
    validate_memory_visibility_context,
)
from nycti.timezones import DEFAULT_TIMEZONE_NAME, resolve_timezone_name
from nycti.usage import record_usage

LOGGER = logging.getLogger(__name__)
DURABLE_MEMORY_RETENTION_MULTIPLIER = 2
_PRIVATE = MemoryVisibility.PRIVATE


@dataclass(frozen=True, slots=True)
class MemoryPromptSettings:
    timezone_name: str
    memory_enabled: bool
    personal_profile_md: str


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


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _same_value(memory: Memory, object_text: str, summary: str) -> bool:
    existing = " ".join((memory.object_text or memory.summary).casefold().split())
    incoming = " ".join((object_text or summary).casefold().split())
    return bool(existing and incoming and existing == incoming)


def _reinforce(memory: Memory, candidate: MemoryCandidate, entities: list[str], now: datetime) -> None:
    memory.confidence = min(max(memory.confidence, candidate.confidence) + 0.04, 1.0)
    memory.reinforcement_count = max(memory.reinforcement_count or 1, 1) + 1
    memory.last_confirmed_at = memory.updated_at = now
    memory.tags = list(dict.fromkeys([*(memory.tags or []), *candidate.tags]))[:5]
    memory.related_entities = list(dict.fromkeys([*(memory.related_entities or []), *entities]))[:6]


class MemoryService:
    def __init__(
        self,
        extractor: MemoryExtractor,
        retriever: MemoryRetriever,
        *,
        llm_client: OpenAIClient,
        embedding_model: str | None,
    ) -> None:
        self.consolidation = MemoryConsolidator(getattr(extractor, "settings", None), llm_client)
        self.extractor = extractor
        self.retriever = retriever
        self.llm_client = llm_client
        self.embedding_model = embedding_model

    def _setting(self, name: str, default: Any) -> Any:
        value = getattr(getattr(self.extractor, "settings", None), name, None)
        return default if value is None else value

    # -- opt-in and per-user settings ----------------------------------------------------

    async def _user_settings(self, session: AsyncSession, user_id: int) -> UserSettings:
        settings = await session.scalar(select(UserSettings).where(UserSettings.user_id == user_id))
        if settings is None:
            settings = UserSettings(user_id=user_id, memory_enabled=False, timezone_name=DEFAULT_TIMEZONE_NAME)
            session.add(settings)
            await session.flush()
        return settings

    async def is_enabled(self, session: AsyncSession, user_id: int) -> bool:
        return (await self._user_settings(session, user_id)).memory_enabled

    async def _memory_enabled(self, session: AsyncSession, user_id: int, known: bool | None = None) -> bool:
        return await self.is_enabled(session, user_id) if known is None else known

    async def get_enabled_user_ids(
        self, session: AsyncSession, *, user_ids: Iterable[int] | None,
    ) -> tuple[int, ...]:
        stmt = select(UserSettings.user_id).where(UserSettings.memory_enabled.is_(True))
        if user_ids is not None:
            wanted = tuple(dict.fromkeys(user_ids))
            if not wanted:
                return ()
            stmt = stmt.where(UserSettings.user_id.in_(wanted))
        return tuple((await session.scalars(stmt)).all())

    async def set_enabled(self, session: AsyncSession, user_id: int, enabled: bool) -> bool:
        settings = await self._user_settings(session, user_id)
        settings.memory_enabled = enabled
        await session.flush()
        guild_ids = set(await session.scalars(
            select(Memory.guild_id).where(Memory.user_id == user_id, Memory.guild_id.is_not(None)).distinct()
        ))
        await session.execute(delete(MemorySnapshot).where(MemorySnapshot.user_id == user_id))
        users = {(user_id, guild) for guild in (*guild_ids, None)} if enabled else set()
        await self._refresh_scopes(session, users, guild_ids, {user_id} if enabled else set(), _now())
        return settings.memory_enabled

    async def get_prompt_settings(self, session: AsyncSession, user_id: int) -> MemoryPromptSettings:
        """Load prompt-facing user settings with one database lookup."""
        settings = await self._user_settings(session, user_id)
        return MemoryPromptSettings(
            timezone_name=resolve_timezone_name(settings.timezone_name),
            memory_enabled=settings.memory_enabled,
            personal_profile_md=settings.personal_profile_md.strip(),
        )

    async def get_timezone_name(self, session: AsyncSession, user_id: int) -> str:
        return (await self.get_prompt_settings(session, user_id)).timezone_name

    async def set_timezone_name(self, session: AsyncSession, user_id: int, timezone_name: str) -> str:
        settings = await self._user_settings(session, user_id)
        settings.timezone_name = resolve_timezone_name(timezone_name)
        await session.flush()
        return settings.timezone_name

    async def get_personal_profile_md(self, session: AsyncSession, user_id: int) -> str:
        return (await self.get_prompt_settings(session, user_id)).personal_profile_md

    async def apply_personal_profile_update(
        self, session: AsyncSession, *, user_id: int, profile_md: str, expected_profile: str | None = None,
    ) -> bool:
        """Persist an explicit profile edit after opt-in and optimistic-state checks."""
        settings = await self._user_settings(session, user_id)
        if not settings.memory_enabled or (
            expected_profile is not None and settings.personal_profile_md.strip() != expected_profile.strip()
        ):
            return False
        cleaned = strip_sensitive_profile_lines(strip_noncaller_profile_lines(clean_profile_markdown(profile_md)))
        if not cleaned:
            return False
        settings.personal_profile_md = cleaned
        await session.flush()
        return True

    async def clear_personal_profile(self, session: AsyncSession, user_id: int) -> bool:
        settings = await self._user_settings(session, user_id)
        had_profile = bool(settings.personal_profile_md.strip())
        settings.personal_profile_md = ""
        await session.flush()
        return had_profile

    # -- hybrid recall -------------------------------------------------------------------

    async def retrieve_relevant(
        self, session: AsyncSession, *, user_id: int, requester_user_id: int, guild_id: int | None,
        query: str, query_embedding: list[float] | None = None, memory_enabled: bool | None = None,
        limit: int | None = None, include_history: bool = False,
    ) -> list[Memory]:
        if not await self._memory_enabled(session, user_id, memory_enabled):
            return []
        return (await self._retrieve(
            session, [await self.get_enabled_user_ids(session, user_ids=None)],
            requester_user_id=requester_user_id, guild_id=guild_id, query=query,
            query_embedding=query_embedding, limit=limit, include_history=include_history,
        ))[0]

    async def retrieve_relevant_for_users(
        self, session: AsyncSession, *, user_ids: Iterable[int], requester_user_id: int, guild_id: int | None,
        query: str, query_embedding: list[float] | None = None, limit: int | None = None,
        include_history: bool = False,
    ) -> dict[int, list[Memory]]:
        enabled = await self.get_enabled_user_ids(session, user_ids=user_ids)
        if not enabled:
            return {}
        results = await self._retrieve(
            session, [(owner,) for owner in enabled], requester_user_id=requester_user_id, guild_id=guild_id,
            query=query, query_embedding=query_embedding, limit=limit, include_history=include_history,
        )
        return dict(zip(enabled, results))

    async def search_memories(
        self, session: AsyncSession, *, requester_user_id: int, guild_id: int | None, query: str,
        owner_user_ids: Iterable[int] | None = None,
        visibility_scopes: Iterable[MemoryVisibility | str] | None = None,
        query_embedding: list[float] | None = None, limit: int | None = None,
        include_history: bool | None = None,
    ) -> list[Memory]:
        """Search memories visible to a requester; suitable for a model-callable read tool."""
        query = query.strip()
        if not await self.is_enabled(session, requester_user_id) or not query:
            return []
        scopes = normalize_visibility_scopes(visibility_scopes)
        owners = await self.get_enabled_user_ids(
            session, user_ids=None if owner_user_ids is None else (int(owner) for owner in owner_user_ids),
        )
        if not scopes or not owners:
            return []
        if include_history is None:
            include_history = build_memory_retrieval_plan(
                query, maximum=self.retriever.settings.memory_retrieval_limit,
            ).include_history
        return (await self._retrieve(
            session, [owners], requester_user_id=requester_user_id, guild_id=guild_id, query=query,
            query_embedding=query_embedding, limit=limit, include_history=include_history,
            visibility_scopes=scopes,
        ))[0]

    async def _retrieve(
        self, session: AsyncSession, owner_groups: list[tuple[int, ...]], *, query: str, **kwargs: Any,
    ) -> list[list[Memory]]:
        """Run gated retrieval once per owner pool, then flush retrieval counters together."""
        results = [
            await self.retriever.retrieve(session, query=query.strip(), owner_user_ids=owners, **kwargs)
            for owners in owner_groups
        ]
        await session.flush()
        return results

    # -- embeddings (optional; lexical recall works without them) -------------------------

    async def generate_retrieval_query_embedding(self, *, query: str) -> EmbeddingResult | None:
        return await self._embed(query, feature="memory_retrieve_embed")

    async def generate_memory_storage_embedding(self, summary: str) -> EmbeddingResult | None:
        return await self._embed(summary, feature="memory_store_embed")

    async def _embed(self, text: str, *, feature: str) -> EmbeddingResult | None:
        text = text.strip()
        if not self.embedding_model or not text:
            return None
        try:
            return await self.llm_client.create_embedding(model=self.embedding_model, feature=feature, text=text)
        except Exception:  # pragma: no cover - defensive provider fallback
            LOGGER.exception("Embedding failed for %s; continuing without an embedding.", feature)
            return None

    @staticmethod
    async def record_retrieval_query_embedding_usage(
        session: AsyncSession, *, guild_id: int | None, usage_user_id: int | None,
        embedding_result: EmbeddingResult,
    ) -> None:
        await record_usage(
            session, usage=embedding_result.usage, guild_id=guild_id, channel_id=None, user_id=usage_user_id,
        )

    async def _embedding_target(
        self, session: AsyncSession, memory_id: int, user_id: int, expected_summary: str,
    ) -> Memory | None:
        if not await self.is_enabled(session, user_id):
            return None
        memory = await session.get(Memory, memory_id)
        if (
            memory is None or memory.user_id != user_id or memory.status != ACTIVE_MEMORY_STATUS
            or memory.embedding is not None or memory.summary != expected_summary
        ):
            return None
        return memory

    async def memory_embedding_target_is_current(
        self, session: AsyncSession, *, memory_id: int, user_id: int, expected_summary: str,
    ) -> bool:
        return await self._embedding_target(session, memory_id, user_id, expected_summary) is not None

    async def attach_memory_embedding(
        self, session: AsyncSession, *, memory_id: int, user_id: int, expected_summary: str,
        embedding: list[float],
    ) -> bool:
        memory = await self._embedding_target(session, memory_id, user_id, expected_summary)
        if memory is None:
            return False
        memory.embedding = embedding
        memory.embedding_model = self.embedding_model
        await session.flush()
        return True

    # -- writes ----------------------------------------------------------------------------

    async def generate_memory_candidates(
        self, *, current_message: str, recent_context: str, correction_context: bool = False,
    ) -> tuple[list[MemoryCandidate], LLMResult | None]:
        """Classify one message into one or more independently keyed facts."""
        return await self.extractor.extract_many(
            current_message=current_message, recent_context=recent_context,
            correction_context=correction_context,
        )

    async def store_memory_candidate(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, channel_id: int | None,
        source_message_id: int | None, candidate: MemoryCandidate,
        visibility: MemoryVisibility | str | None = None, candidate_embedding: list[float] | None = None,
    ) -> Memory | None:
        """Persist an already classified candidate without external provider calls."""
        candidate_text = "\n".join(
            (candidate.summary, candidate.source_excerpt, str(candidate.object_text or ""))
        )
        if contains_sensitive_pattern(candidate_text) or not await self.is_enabled(session, user_id):
            return None
        now = _now()
        scope_visibility = validate_memory_visibility_context(
            getattr(candidate, "suggested_visibility", _PRIVATE)
            if visibility is None and guild_id is not None
            else visibility or _PRIVATE,
            guild_id=guild_id,
        )
        kind = coerce_enum(MemoryKind, getattr(candidate, "memory_kind", None), MemoryKind.FACT)
        subject_key = build_subject_key(
            user_id=user_id, guild_id=guild_id, kind=kind, visibility=scope_visibility.value,
        )
        predicate = str(getattr(candidate, "predicate", "") or "general_fact")[:64]
        operation = coerce_enum(MemoryOperation, getattr(candidate, "operation", None), MemoryOperation.UPSERT)
        scope = owner_scope(user_id, guild_id, scope_visibility, kind)
        current = await session.scalar(
            newest(active_rows(*scope, Memory.subject_key == subject_key, Memory.predicate == predicate))
        )
        if operation is MemoryOperation.RETRACT:
            if current is not None:
                close_memory(current, MemoryStatus.RETRACTED, now)
                await session.flush()
            return current

        object_text = str(getattr(candidate, "object_text", "") or candidate.summary).strip()[:180]
        entities = list(getattr(candidate, "related_entities", ()) or ())[:6]
        supersedes_id: int | None = None
        reinforced: Memory | None
        if current is not None and _same_value(current, object_text, candidate.summary):
            reinforced = current
            current.summary = candidate.summary or current.summary
            current.object_text = object_text or current.object_text
        else:
            if current is not None:
                close_memory(current, MemoryStatus.SUPERSEDED, now)
                supersedes_id = current.id
            # A matching summary under another key is revived instead of duplicated.
            reinforced = await session.scalar(active_rows(*scope, func.lower(Memory.summary) == candidate.summary.lower()))
            if reinforced is not None:
                reinforced.memory_kind = kind.value
                reinforced.status = MemoryStatus.ACTIVE.value
                reinforced.subject_key = subject_key
                reinforced.predicate = predicate
                reinforced.object_text = object_text
                if candidate_embedding and reinforced.embedding is None:
                    reinforced.embedding = candidate_embedding
                    reinforced.embedding_model = self.embedding_model
        if reinforced is not None:
            _reinforce(reinforced, candidate, entities, now)
            await session.flush()
            return reinforced

        ttl_days = getattr(candidate, "ttl_days", None)
        return await insert_memory(
            session, now, guild_id=guild_id, channel_id=channel_id, user_id=user_id,
            source_message_id=source_message_id, visibility=scope_visibility.value,
            category=candidate.category, memory_kind=kind.value, subject_key=subject_key,
            predicate=predicate, object_text=object_text, summary=candidate.summary,
            source_excerpt=candidate.source_excerpt, tags=candidate.tags, embedding=candidate_embedding,
            embedding_model=self.embedding_model, confidence=candidate.confidence, consolidation_count=0,
            related_entities=entities, supersedes_id=supersedes_id,
            expires_at=(
                now + timedelta(days=ttl_days)
                if kind is MemoryKind.WORKING and isinstance(ttl_days, int)
                else None
            ),
        )

    async def set_memory_visibility(
        self, session: AsyncSession, *, requester_user_id: int, memory_id: int,
        visibility: MemoryVisibility | str, guild_id: int | None,
    ) -> Memory | None:
        """Apply an owner-only visibility change after an outer confirmation boundary."""
        memory = await session.get(Memory, memory_id)
        if memory is None or memory.user_id != requester_user_id:
            return None
        target = validate_memory_visibility_context(visibility, guild_id=memory.guild_id)
        if target is not _PRIVATE and (guild_id is None or memory.guild_id != guild_id):
            return None
        memory.visibility = target.value
        kind = coerce_enum(MemoryKind, memory.memory_kind, MemoryKind.FACT)
        if target is MemoryVisibility.LORE:
            kind = MemoryKind.LORE
            memory.memory_kind = kind.value
        memory.subject_key = build_subject_key(
            user_id=memory.user_id, guild_id=memory.guild_id, kind=kind, visibility=target.value,
        )
        memory.updated_at = _now()
        await session.flush()
        await self.rebuild_memory_snapshots(session, user_id=memory.user_id, guild_id=memory.guild_id)
        return memory

    async def list_memories(self, session: AsyncSession, user_id: int, limit: int = 10) -> list[Memory]:
        stmt = select(Memory).where(Memory.user_id == user_id).order_by(desc(Memory.created_at)).limit(limit)
        return list((await session.scalars(stmt)).all())

    async def delete_memory(self, session: AsyncSession, user_id: int, memory_id: int) -> bool:
        memory = await session.get(Memory, memory_id)
        if memory is None or memory.user_id != user_id:
            return False
        guild_id = memory.guild_id
        await session.delete(memory)
        await session.flush()
        await self.rebuild_memory_snapshots(session, user_id=user_id, guild_id=guild_id)
        return True

    # -- prompt snapshots and typed watchlist ----------------------------------------------

    async def get_memory_snapshot_blocks(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, memory_enabled: bool | None = None,
    ) -> MemorySnapshotBlocks:
        if not await self._memory_enabled(session, user_id, memory_enabled):
            return MemorySnapshotBlocks()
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

    async def get_active_market_watchlist(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, now: datetime | None = None,
        memory_enabled: bool | None = None,
    ) -> ActiveMarketWatchlist:
        if not await self._memory_enabled(session, user_id, memory_enabled):
            return ActiveMarketWatchlist()
        explicit = await session.scalar(select(UserSettings.market_watchlist).where(UserSettings.user_id == user_id))
        return await resolve_watchlist(session, user_id=user_id, guild_id=guild_id, explicit=explicit, now=now)

    async def rebuild_memory_snapshots(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, now: datetime | None = None,
    ) -> MemorySnapshotBlocks:
        enabled = {user_id} if await self.is_enabled(session, user_id) else set()
        guilds = {guild_id} if guild_id is not None else set()
        await self._refresh_scopes(session, {(user_id, guild_id)}, guilds, enabled, now or _now())
        return await self.get_memory_snapshot_blocks(session, user_id=user_id, guild_id=guild_id)

    async def refresh_all_memory_snapshots(self, session: AsyncSession, *, now: datetime | None = None) -> int:
        enabled = set(await self.get_enabled_user_ids(session, user_ids=None))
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
        await self._refresh_scopes(session, users, guilds, enabled, now or _now())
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
                await self._rebuild_snapshot(session, owner, guild, now)
        for guild in sorted(guilds):
            await self._rebuild_snapshot(session, None, guild, now)
        await session.flush()

    async def _rebuild_snapshot(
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
            max_chars=(
                self._setting("memory_user_snapshot_max_chars", 2400)
                if private else self._setting("memory_guild_snapshot_max_chars", 2200)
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
                scope_key=key, scope_type=scope_type, user_id=user_id, guild_id=guild_id, created_at=now,
            )
            session.add(existing)
        existing.content_md = built.content_md
        existing.source_memory_ids = list(built.source_memory_ids)
        existing.item_count = len(built.source_memory_ids)
        existing.source_fingerprint = built.fingerprint
        existing.updated_at = now

    # -- retention ---------------------------------------------------------------------------

    async def prune_stale_memories(
        self, session: AsyncSession, *, now: datetime, never_retrieved_older_than_days: int,
        stale_retrieved_older_than_days: int,
    ) -> int:
        never_retrieved_days = max(never_retrieved_older_than_days, 1)
        stale_retrieved_days = max(stale_retrieved_older_than_days, 1)
        activity_at = func.coalesce(Memory.last_confirmed_at, Memory.updated_at, Memory.created_at)

        def aged_out(multiplier: int) -> Any:
            """Unused rows past the creation window, or retrieved rows past the stale window."""
            created_cutoff = now - timedelta(days=never_retrieved_days * multiplier)
            retrieved_cutoff = now - timedelta(days=stale_retrieved_days * multiplier)
            return or_(
                and_(
                    Memory.times_retrieved <= 0,
                    Memory.last_retrieved_at.is_(None),
                    activity_at < created_cutoff,
                ),
                and_(
                    Memory.last_retrieved_at.is_not(None),
                    Memory.last_retrieved_at < retrieved_cutoff,
                    activity_at < retrieved_cutoff,
                ),
            )

        durable = or_(
            and_(
                Memory.memory_kind.in_([MemoryKind.FACT.value, MemoryKind.LORE.value, MemoryKind.SUMMARY.value]),
                Memory.category.not_in(["plan", "routine"]),
            ),
            func.coalesce(Memory.reinforcement_count, 1) >= 2,
        )
        await session.execute(
            update(Memory)
            .where(Memory.status == ACTIVE_MEMORY_STATUS, ~window_open(now))
            .values(status=MemoryStatus.EXPIRED.value, updated_at=now)
        )
        result = await session.execute(delete(Memory).where(or_(
            and_(
                Memory.status != ACTIVE_MEMORY_STATUS,
                func.coalesce(Memory.updated_at, Memory.created_at) < now - timedelta(days=stale_retrieved_days),
            ),
            and_(
                Memory.status == ACTIVE_MEMORY_STATUS,
                or_(
                    and_(durable, aged_out(DURABLE_MEMORY_RETENTION_MULTIPLIER)),
                    and_(~durable, aged_out(1)),
                ),
            ),
        )))
        return int(result.rowcount or 0)

    @staticmethod
    def format_memory_list(memories: list[Memory]) -> str:
        if not memories:
            return "No stored memories yet."
        lines = []
        for memory in memories:
            summary = memory.summary if len(memory.summary) <= 110 else f"{memory.summary[:107]}..."
            memory_kind = getattr(memory, "memory_kind", MemoryKind.FACT.value)
            status = getattr(memory, "status", MemoryStatus.ACTIVE.value)
            lines.append(
                f"`{memory.id}` [{memory_kind}; {status}; {memory.visibility}] {summary} "
                f"(confidence {memory.confidence:.2f})"
            )
        return "\n".join(lines)
