"""Plan with a short read, generate outside the DB, then revalidate in the write transaction."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.config import Settings
from nycti.db.models import AppState, Memory, UserSettings
from nycti.formatting import parse_json_object_payload
from nycti.llm.client import LLMResult, OpenAIClient
from nycti.memory.extractor import coerce_json_bool
from nycti.memory.filtering import contains_sensitive_pattern, contains_transient_memory_pattern
from nycti.memory.lifecycle import MemoryKind, MemoryStatus, as_utc, close_memory, normalize_related_entities
from nycti.memory.queries import active_rows, insert_memory, newest, owner_scope, window_open
from nycti.memory.visibility import MemoryVisibility

LOGGER = logging.getLogger(__name__)
MEMORY_CONSOLIDATION_STATE_PREFIX = "memory_consolidated_at"
MAX_CONSOLIDATION_SOURCES = 24
MAX_CONSOLIDATED_SUMMARY_CHARS = 480
_PRIVATE = MemoryVisibility.PRIVATE
_CONSOLIDATION_PROMPT = (
    "Consolidate durable memory facts into one compact overview only when at least two facts "
    "form a coherent, useful picture. Do not infer new facts, merge contradictions, include "
    "sensitive details, or erase source facts. Return JSON only with keys: "
    "should_consolidate, summary, source_ids, related_entities."
)


@dataclass(frozen=True, slots=True)
class MemoryConsolidationSource:
    id: int
    memory_kind: str
    predicate: str | None
    object_text: str | None
    summary: str


@dataclass(frozen=True, slots=True)
class MemoryConsolidationPlan:
    user_id: int
    guild_id: int | None
    current_time: datetime
    state_key: str
    sources: tuple[MemoryConsolidationSource, ...]


@dataclass(frozen=True, slots=True)
class MemoryConsolidationDecision:
    summary: str
    source_ids: tuple[int, ...]
    related_entities: tuple[str, ...]


def _consolidation_sources(user_id: int, now: datetime) -> Any:
    """Active private fact/episode rows eligible to feed a consolidated summary."""
    return active_rows(
        window_open(now),
        Memory.user_id == user_id,
        Memory.visibility == _PRIVATE.value,
        Memory.memory_kind.in_([MemoryKind.FACT.value, MemoryKind.EPISODE.value]),
    )


def _source_of(memory: Memory) -> MemoryConsolidationSource:
    return MemoryConsolidationSource(
        id=int(memory.id), memory_kind=memory.memory_kind, predicate=memory.predicate,
        object_text=memory.object_text, summary=memory.summary,
    )


async def _enabled(session: AsyncSession, user_id: int) -> bool:
    return bool(await session.scalar(select(UserSettings.memory_enabled).where(UserSettings.user_id == user_id)))


@dataclass(slots=True, repr=False)
class MemoryConsolidator:
    settings: Settings | None
    llm_client: OpenAIClient

    async def prepare(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, now: datetime | None = None,
    ) -> MemoryConsolidationPlan | None:
        if not await _enabled(session, user_id):
            return None
        current_time = now or datetime.now(timezone.utc)
        state_key = f"{MEMORY_CONSOLIDATION_STATE_PREFIX}:{user_id}"
        state = await session.get(AppState, state_key)
        try:
            last_run = as_utc(datetime.fromisoformat(state.value)) if state is not None else None
        except ValueError:
            last_run = None
        cooldown = getattr(self.settings, "memory_consolidation_cooldown_seconds", 21600)
        if last_run is not None and (current_time - last_run).total_seconds() < cooldown:
            return None
        rows = await session.scalars(newest(_consolidation_sources(user_id, current_time)).limit(MAX_CONSOLIDATION_SOURCES))
        sources = tuple(_source_of(memory) for memory in rows.all())
        if len(sources) < getattr(self.settings, "memory_consolidation_min_memories", 6):
            return None
        return MemoryConsolidationPlan(user_id, guild_id, current_time, state_key, sources)

    async def generate(
        self, plan: MemoryConsolidationPlan,
    ) -> tuple[MemoryConsolidationDecision | None, LLMResult | None]:
        model = getattr(self.settings, "openai_memory_model", None)
        if not model:
            return None, None
        availability_check = getattr(self.llm_client, "is_model_available", None)
        if callable(availability_check) and not availability_check(model):
            return None, None
        memory_lines = "\n".join(
            f"- id={source.id}; kind={source.memory_kind}; predicate={source.predicate or '(legacy)'}; "
            f"summary={source.summary}"
            for source in plan.sources
        )
        try:
            result = await self.llm_client.complete_chat(
                model=model,
                feature="memory_consolidate",
                max_tokens=480,
                temperature=0,
                request_timeout_seconds=8.0,
                request_max_retries=0,
                messages=[
                    {"role": "system", "content": _CONSOLIDATION_PROMPT},
                    {
                        "role": "user",
                        "content": (
                            f"Active memories for user_id={plan.user_id}:\n{memory_lines}\n\n"
                            "Keep summary under 480 characters and choose 2-12 source IDs from this list."
                        ),
                    },
                ],
            )
        except Exception as exc:
            LOGGER.warning(
                "Memory consolidation deferred after provider failure: %s", " ".join(str(exc).split())[:240],
            )
            return None, None
        payload = parse_json_object_payload(result.text)
        if not payload or not coerce_json_bool(payload.get("should_consolidate")):
            return None, result
        summary = " ".join(str(payload.get("summary", "")).split())[:MAX_CONSOLIDATED_SUMMARY_CHARS]
        if not summary or contains_sensitive_pattern(summary) or contains_transient_memory_pattern(summary):
            return None, result
        ids = payload.get("source_ids")
        if not isinstance(ids, list):
            return None, result
        allowed_ids = {source.id for source in plan.sources}
        source_ids = list(dict.fromkeys(
            int(value)
            for value in ids
            if isinstance(value, int) and not isinstance(value, bool) and int(value) in allowed_ids
        ))[:12]
        if len(source_ids) < 2:
            return None, result
        decision = MemoryConsolidationDecision(
            summary=summary,
            source_ids=tuple(source_ids),
            related_entities=normalize_related_entities(payload.get("related_entities")),
        )
        return decision, result

    async def apply(
        self, session: AsyncSession, *, plan: MemoryConsolidationPlan,
        decision: MemoryConsolidationDecision | None,
    ) -> Memory | None:
        if not await _enabled(session, plan.user_id):
            return None
        state = await session.get(AppState, plan.state_key)
        stamp = plan.current_time.astimezone(timezone.utc).isoformat()
        if state is None:
            session.add(AppState(key=plan.state_key, value=stamp))
        else:
            state.value = stamp
        await session.flush()
        if decision is None:
            return None
        # A summary cannot be edited by dropping citations: every cited fact must still match.
        planned = {source.id: source for source in plan.sources}
        rows = await session.scalars(
            _consolidation_sources(plan.user_id, datetime.now(timezone.utc))
            .where(Memory.id.in_(decision.source_ids)).execution_options(populate_existing=True)
        )
        unchanged = [memory for memory in rows.all() if planned.get(int(memory.id)) == _source_of(memory)]
        source_ids = list(decision.source_ids)
        if len(unchanged) < 2 or len(unchanged) != len(source_ids):
            return None
        subject_key = f"user:{plan.user_id}"
        existing = await session.scalar(newest(active_rows(
            *owner_scope(plan.user_id, plan.guild_id, _PRIVATE, MemoryKind.SUMMARY),
            Memory.subject_key == subject_key,
            Memory.predicate == "consolidated_context",
        )))
        supersedes_id, consolidation_count = None, 1
        if existing is not None:
            if existing.source_memory_ids == source_ids and existing.summary == decision.summary:
                existing.last_confirmed_at = plan.current_time
                existing.reinforcement_count += 1
                await session.flush()
                return existing
            close_memory(existing, MemoryStatus.CONSOLIDATED, plan.current_time)
            supersedes_id = existing.id
            consolidation_count = (existing.consolidation_count or 0) + 1
        confidences = [memory.confidence for memory in unchanged]
        return await insert_memory(
            session, plan.current_time, guild_id=plan.guild_id, user_id=plan.user_id,
            visibility=_PRIVATE.value, category="project", memory_kind=MemoryKind.SUMMARY.value,
            subject_key=subject_key, predicate="consolidated_context", object_text=decision.summary,
            summary=decision.summary, source_excerpt=None, tags=["consolidated"],
            confidence=min(sum(confidences) / len(source_ids), 1.0),
            consolidation_count=consolidation_count, related_entities=list(decision.related_entities),
            source_memory_ids=source_ids, supersedes_id=supersedes_id,
        )
