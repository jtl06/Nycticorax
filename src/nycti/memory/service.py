"""Memory lifecycle service: opt-in settings, recall, writes and prompt snapshots.

Every method takes the caller's session and only flushes; callers own commit boundaries.
Provider calls (``generate_*``) never touch a session, and every write re-checks opt-in
and row state so work planned in one transaction cannot apply stale decisions in another.
Recall and prompt snapshots re-check every owner's opt-in in SQL on each read.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, delete, desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import Memory, UserSettings
from nycti.llm.types import EmbeddingResult, LLMResult, MemoryModel
from nycti.memory.consolidation import MemoryConsolidator
from nycti.memory.extractor import MemoryCandidate, MemoryExtractor
from nycti.memory.filtering import contains_sensitive_pattern, tokenize
from nycti.memory.lifecycle import (
    ACTIVE_MEMORY_STATUS,
    MemoryKind,
    MemoryOperation,
    MemoryStatus,
    build_memory_retrieval_plan,
    build_subject_key,
    coerce_enum,
    normalize_predicate,
)
from nycti.memory.profile import (
    clean_profile_markdown,
    strip_noncaller_profile_lines,
    strip_sensitive_profile_lines,
)
from nycti.memory.queries import MemoryAccess, load_candidates, opted_in, unexpired, valid_at
from nycti.memory.retriever import MemoryRetriever
from nycti.memory.snapshots import MemorySnapshotBlocks, prompt_snapshot
from nycti.memory.visibility import (
    MemoryVisibility,
    validate_memory_visibility_context,
)
from nycti.memory.watchlists import ActiveMarketWatchlist, resolve_watchlist
from nycti.memory.writes import (
    admit_memory_candidate,
    apply_memory_write,
    decide_memory_write,
    invalidate_derivatives,
    is_sensitive_candidate,
    load_write_targets,
)
from nycti.timezones import DEFAULT_TIMEZONE_NAME, resolve_timezone_name
from nycti.usage import record_usage
from nycti.timing import elapsed_ms

LOGGER = logging.getLogger(__name__)
DURABLE_MEMORY_RETENTION_MULTIPLIER = 2
_PRIVATE = MemoryVisibility.PRIVATE


@dataclass(frozen=True, slots=True)
class MemoryPromptSettings:
    user_id: int
    timezone_name: str
    memory_enabled: bool
    personal_profile_md: str
    market_watchlist: tuple[str, ...] | None


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MemoryService:
    def __init__(
        self,
        extractor: MemoryExtractor,
        retriever: MemoryRetriever,
        *,
        llm_client: MemoryModel,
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
        return bool(await session.scalar(select(UserSettings.memory_enabled).where(UserSettings.user_id == user_id)))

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
        return settings.memory_enabled

    async def get_prompt_settings(self, session: AsyncSession, user_id: int) -> MemoryPromptSettings:
        """Load prompt-facing user settings with one database lookup."""
        settings = await self._user_settings(session, user_id)
        watchlist = settings.market_watchlist
        return MemoryPromptSettings(
            user_id=user_id, market_watchlist=tuple(watchlist) if watchlist is not None else None,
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

    async def recall_for_prompt(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, query: str,
        query_embedding: list[float] | None = None, settings: MemoryPromptSettings | None = None,
        limit: int | None = None, include_history: bool = False, now: datetime | None = None,
        timings: dict[str, int] | None = None, related_user_ids: Iterable[int] = (),
    ) -> tuple[MemorySnapshotBlocks, list[Memory]]:
        """Build the stable profile and query-specific hits from one bounded, authorized read."""
        settings = settings or await self.get_prompt_settings(session, user_id)
        if settings.user_id != user_id or not settings.memory_enabled:
            return MemorySnapshotBlocks(), []
        now = now or _now()
        candidates = await load_candidates(
            session, MemoryAccess(user_id, guild_id), now,
            include_history=include_history, include_embeddings=bool(query_embedding),
        )
        matches = self.retriever.rank(
            candidates, now=now, query=query.strip(), query_embedding=query_embedding, limit=limit,
            related_user_ids=related_user_ids,
        ) if query.strip() else []
        if matches:
            await session.flush()

        # Give exact matches precedence. Removing a source also excludes its derived overview.
        started = time.perf_counter()
        covered = {row.id for row in matches}
        for row in matches:
            if row.memory_kind == MemoryKind.SUMMARY:
                covered.update(row.source_memory_ids or ())
        blocks = prompt_snapshot(
            [row for row in candidates if row.id not in covered], user_id=user_id, guild_id=guild_id, now=now,
            user_max_chars=self._setting("memory_user_snapshot_max_chars", 2400),
            guild_max_chars=self._setting("memory_guild_snapshot_max_chars", 2200),
        )
        if timings is not None:
            timings["ctx_snapshot_ms"] = elapsed_ms(started)
        return blocks, matches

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
        if include_history is None:
            include_history = build_memory_retrieval_plan(
                query, maximum=self.retriever.settings.memory_retrieval_limit,
            ).include_history
        return await self.retriever.retrieve(
            session, owner_user_ids=owner_user_ids, requester_user_id=requester_user_id, guild_id=guild_id, query=query,
            query_embedding=query_embedding, limit=limit, include_history=include_history,
            visibility_scopes=visibility_scopes,
        )

    # -- embeddings (optional; lexical recall works without them) -------------------------

    async def generate_retrieval_query_embedding(self, *, query: str) -> EmbeddingResult | None:
        return await self._embed(query.strip(), feature="memory_retrieve_embed")

    async def generate_memory_storage_embeddings(self, summaries: list[str]) -> EmbeddingResult | None:
        return await self._embed(summaries, feature="memory_store_embed")

    async def _embed(self, text: str | list[str], *, feature: str) -> EmbeddingResult | None:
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

    async def embedding_targets(
        self, session: AsyncSession, *, user_id: int, expected: dict[int, str],
    ) -> dict[int, str]:
        """Recheck the owner, exact text and open validity window before sending a batch."""
        rows = await session.execute(opted_in(select(Memory.id, Memory.summary, Memory.embedding)).where(
            Memory.id.in_(expected), Memory.user_id == user_id, valid_at(_now()),
        ))
        # Both SQL NULL and a JSON null represent a missing vector.
        return {key: summary for key, summary, vector in rows if vector is None and expected[key] == summary}

    async def attach_memory_embeddings(
        self, session: AsyncSession, *, user_id: int, targets: dict[int, str], embeddings: list[list[float]],
    ) -> int:
        """After external I/O discard changed rows without shifting their vectors onto a neighbor."""
        if len(targets) != len(embeddings):
            return 0
        current = await self.embedding_targets(session, user_id=user_id, expected=targets)
        updates = [
            {"id": key, "embedding": vector, "embedding_model": self.embedding_model}
            for key, vector in zip(targets, embeddings, strict=True) if key in current
        ]
        if updates:
            await session.execute(update(Memory), updates)
        return len(updates)

    # -- writes ----------------------------------------------------------------------------

    async def extraction_keys(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, message: str,
    ) -> tuple[str, ...] | None:
        """Return a few existing attribute names, not values, to link corrections across turns."""
        if not await self.is_enabled(session, user_id):
            return None
        access = MemoryAccess(user_id, guild_id, frozenset({_PRIVATE, MemoryVisibility.LORE}), private_guild_bound=True)
        stmt = opted_in(select(Memory.visibility, Memory.predicate)).where(
            valid_at(_now()), or_(*access.pools()), Memory.memory_kind.in_([MemoryKind.FACT, MemoryKind.LORE]),
        ).order_by(Memory.last_confirmed_at.desc(), Memory.id.desc()).limit(64)
        keys = dict.fromkeys(
            f"{scope}:{key}" for scope, key in await session.execute(stmt)
            if key and not key.startswith(("legacy_", "stock_ticker_interest_", "emoji_meaning_"))
            and key == normalize_predicate(key, fallback="") and not contains_sensitive_pattern(key.replace("_", " "))
        )
        words = set(tokenize(message))
        return tuple(sorted(keys, key=lambda key: -len(words.intersection(tokenize(key))))[:8])

    async def generate_memory_candidates(
        self, *, current_message: str, recent_context: str, correction_context: bool = False,
        known_keys: tuple[str, ...] = (),
    ) -> tuple[list[MemoryCandidate], LLMResult | None]:
        """Classify one message into one or more independently keyed facts."""
        return await self.extractor.extract_many(
            current_message=current_message, recent_context=recent_context,
            correction_context=correction_context, known_keys=known_keys,
        )

    async def store_memory_candidate(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, channel_id: int | None,
        source_message_id: int | None, candidate: MemoryCandidate,
        visibility: MemoryVisibility | str | None = None, candidate_embedding: list[float] | None = None,
    ) -> Memory | None:
        """Persist an already classified candidate without external provider calls.

        Sensitivity gate, then the per-write opt-in re-check,
        then pure admission and policy (``memory.writes``) around a scoped lookup.
        """
        if is_sensitive_candidate(candidate) or not await self.is_enabled(session, user_id):
            return None
        write = admit_memory_candidate(
            candidate, user_id=user_id, guild_id=guild_id, channel_id=channel_id,
            source_message_id=source_message_id, visibility=visibility,
        )
        now = _now()
        if write.kind is MemoryKind.WORKING and write.operation is MemoryOperation.UPSERT and write.expires_at(now) is None:
            return None
        current, twin = await load_write_targets(session, write, now=now)
        return await apply_memory_write(
            session, write, decide_memory_write(write, current=current, twin=twin), now=now,
            embedding=candidate_embedding, embedding_model=self.embedding_model,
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
        if memory.visibility == target:
            return memory
        if memory.memory_kind == MemoryKind.SUMMARY:
            return None  # A derived private overview is not independently shareable.
        await invalidate_derivatives(session, memory, _now())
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
        return memory

    async def list_memories(self, session: AsyncSession, user_id: int, limit: int = 10) -> list[Memory]:
        stmt = select(Memory).where(Memory.user_id == user_id).order_by(desc(Memory.created_at)).limit(limit)
        return list((await session.scalars(stmt)).all())

    async def delete_memory(self, session: AsyncSession, user_id: int, memory_id: int) -> bool:
        memory = await session.get(Memory, memory_id)
        if memory is None or memory.user_id != user_id:
            return False
        await invalidate_derivatives(session, memory, _now(), forget=True)
        await session.delete(memory)
        await session.flush()
        return True

    # -- typed watchlist ---------------------------------------------------

    async def get_active_market_watchlist(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, now: datetime | None = None,
        settings: MemoryPromptSettings | None = None,
    ) -> ActiveMarketWatchlist:
        settings = settings or await self.get_prompt_settings(session, user_id)
        if settings.user_id != user_id or not settings.memory_enabled:
            return ActiveMarketWatchlist()
        return await resolve_watchlist(
            session, user_id=user_id, guild_id=guild_id, explicit=settings.market_watchlist, now=now,
        )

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
            .where(Memory.status == ACTIVE_MEMORY_STATUS, ~unexpired(now))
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
        return int(getattr(result, "rowcount", 0) or 0)

    @staticmethod
    def format_memory_list(memories: list[Memory]) -> str:
        if not memories:
            return "No stored memories yet."
        lines = []
        for memory in memories:
            summary = memory.summary if len(memory.summary) <= 110 else f"{memory.summary[:107]}..."
            lines.append(
                f"`{memory.id}` [{memory.memory_kind}; {memory.status}; {memory.visibility}] {summary} "
                f"(confidence {memory.confidence:.2f})"
            )
        return "\n".join(lines)
