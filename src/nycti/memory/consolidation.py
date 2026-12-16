"""Plan with a short read, generate outside the DB, then revalidate in the write transaction."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Any

from sqlalchemy import Row, select
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.timezones import as_utc
from nycti.config import Settings
from nycti.db.models import AppState, Memory
from nycti.llm.payloads import coerce_json_bool, parse_json_object_payload
from nycti.llm.types import LLMResult, TextModel
from nycti.memory.extractor import complete_memory
from nycti.memory.filtering import contains_sensitive_pattern, contains_transient_memory_pattern
from nycti.memory.lifecycle import (
    SUMMARY_SOURCES, MemoryKind, MemoryStatus, close_memory, new_memory, normalize_related_entities, valid_source_ids,
)
from nycti.memory.profile import MemoryPreferences
from nycti.memory.queries import current_values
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
class MemoryConsolidationPlan:
    user_id: int
    guild_id: int | None
    current_time: datetime
    state_key: str
    sources: tuple[Row[tuple[int, str, str | None, str | None, str]], ...]


@dataclass(frozen=True, slots=True)
class MemoryConsolidationDecision:
    summary: str
    source_ids: tuple[int, ...]
    related_entities: tuple[str, ...]


def _consolidation_sources(user_id: int, now: datetime) -> Any:
    """Active private fact/episode rows eligible to feed a consolidated summary."""
    return current_values(now, Memory.id, Memory.memory_kind, Memory.predicate, Memory.object_text, Memory.summary).where(
        Memory.user_id == user_id, Memory.visibility == _PRIVATE, Memory.memory_kind.in_(SUMMARY_SOURCES),
    )


@dataclass(slots=True, repr=False)
class MemoryConsolidator:
    settings: Settings | None
    llm_client: TextModel

    async def prepare(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, now: datetime | None = None,
    ) -> MemoryConsolidationPlan | None:
        if not await MemoryPreferences.is_enabled(session, user_id):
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
        stmt = _consolidation_sources(user_id, current_time).order_by(Memory.updated_at.desc(), Memory.created_at.desc())
        sources = tuple(await session.execute(stmt.limit(MAX_CONSOLIDATION_SOURCES)))
        if len(sources) < getattr(self.settings, "memory_consolidation_min_memories", 6):
            return None
        return MemoryConsolidationPlan(user_id, guild_id, current_time, state_key, sources)

    async def generate(
        self, plan: MemoryConsolidationPlan,
    ) -> tuple[MemoryConsolidationDecision | None, LLMResult | None]:
        memory_lines = "\n".join(
            f"- id={source.id}; kind={source.memory_kind}; predicate={source.predicate or '(legacy)'}; "
            f"summary={source.summary}"
            for source in plan.sources
        )
        try:
            result = await complete_memory(
                self.llm_client, getattr(self.settings, "openai_memory_model", None),
                feature="memory_consolidate", max_tokens=480, system=_CONSOLIDATION_PROMPT, prompt=(
                    f"Active memories for user_id={plan.user_id}:\n{memory_lines}\n\n"
                    "Keep summary under 480 characters and choose 2-12 source IDs from this list."
                ),
            )
        except Exception as exc:
            LOGGER.warning("Memory consolidation deferred after provider failure: %s", type(exc).__name__)
            return None, None
        if result is None:
            return None, None
        payload = parse_json_object_payload(result.text)
        if not payload or not coerce_json_bool(payload.get("should_consolidate")):
            return None, result
        raw = payload.get("summary")
        if not isinstance(raw, str):
            return None, result
        summary = " ".join(raw.split())[:MAX_CONSOLIDATED_SUMMARY_CHARS]
        if not summary or contains_sensitive_pattern(summary) or contains_transient_memory_pattern(summary):
            return None, result
        ids = payload.get("source_ids")
        if not valid_source_ids(ids) or not set(ids) <= {source.id for source in plan.sources}:
            return None, result
        return MemoryConsolidationDecision(
            summary, tuple(ids), normalize_related_entities(payload.get("related_entities")),
        ), result

    async def apply(
        self, session: AsyncSession, *, plan: MemoryConsolidationPlan,
        decision: MemoryConsolidationDecision | None,
    ) -> Memory | None:
        if not await MemoryPreferences.is_enabled(session, plan.user_id):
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
        stmt = _consolidation_sources(plan.user_id, datetime.now(timezone.utc)).where(Memory.id.in_(decision.source_ids))
        # Compare the same projected columns, but use the latest confidences for the mean.
        rows = await session.execute(stmt.add_columns(Memory.confidence))
        confidences = [row.confidence for row in rows if row[:-1] == planned.get(row.id)]
        source_ids = list(decision.source_ids)
        if not valid_source_ids(source_ids) or len(confidences) != len(source_ids):
            return None
        existing = await session.scalar(select(Memory).where(
            Memory.user_id == plan.user_id, Memory.visibility == _PRIVATE, Memory.memory_kind == MemoryKind.SUMMARY,
            Memory.status == MemoryStatus.ACTIVE, Memory.subject_key == f"user:{plan.user_id}",
            Memory.predicate == "consolidated_context",
        ).order_by(Memory.updated_at.desc(), Memory.created_at.desc()))
        if existing is not None:
            if existing.source_memory_ids == source_ids and existing.summary == decision.summary:
                existing.last_confirmed_at = plan.current_time
                existing.reinforcement_count += 1
                await session.flush()
                return existing
            close_memory(existing, MemoryStatus.CONSOLIDATED, plan.current_time)
        summary = new_memory(
            plan.current_time, guild_id=plan.guild_id, user_id=plan.user_id,
            visibility=_PRIVATE.value, category="project", memory_kind=MemoryKind.SUMMARY.value,
            predicate="consolidated_context", object_text=decision.summary, summary=decision.summary, tags=["consolidated"],
            confidence=min(sum(confidences) / len(source_ids), 1.0), related_entities=list(decision.related_entities),
            consolidation_count=(existing.consolidation_count or 0) + 1 if existing else 1,
            source_memory_ids=source_ids, supersedes_id=existing.id if existing else None,
        )
        session.add(summary)
        await session.flush()
        return summary
