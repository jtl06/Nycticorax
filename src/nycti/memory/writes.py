"""Durable memory write lifecycle: admit, load, decide, apply.

``is_sensitive_candidate``, ``admit_memory_candidate`` and ``decide_memory_write`` are pure.
Lookup, invalidation and mutation run in the caller's session and never call a provider. Opt-in is re-checked by the caller between the
sensitivity gate and admission, matching the original order.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import Memory
from nycti.memory.extractor import MemoryCandidate
from nycti.memory.filtering import contains_sensitive_pattern
from nycti.memory.lifecycle import (
    MAX_PREDICATE_CHARS,
    MAX_RELATED_ENTITIES,
    MemoryKind,
    MemoryOperation,
    MemoryStatus,
    build_subject_key,
    close_memory,
    coerce_enum,
)
from nycti.memory.queries import (
    active_rows,
    insert_memory,
    newest,
    owner_scope,
    window_open,
)
from nycti.memory.visibility import MemoryVisibility, validate_memory_visibility_context

MAX_OBJECT_TEXT_CHARS = 180
MAX_REINFORCED_TAGS = 5
_PRIVATE = MemoryVisibility.PRIVATE


@dataclass(frozen=True, slots=True)
class MemoryWrite:
    """An admitted candidate, normalized to its owner scope and fact key."""

    candidate: MemoryCandidate
    user_id: int
    guild_id: int | None
    channel_id: int | None
    source_message_id: int | None
    visibility: MemoryVisibility
    kind: MemoryKind
    operation: MemoryOperation
    subject_key: str
    predicate: str
    object_text: str
    related_entities: tuple[str, ...]

    def owner_scope(self) -> list[Any]:
        return owner_scope(self.user_id, self.guild_id, self.visibility, self.kind)

    def has_key(self, memory: Memory) -> bool:
        return memory.subject_key == self.subject_key and memory.predicate == self.predicate

    def expires_at(self, now: datetime) -> datetime | None:
        ttl_days = getattr(self.candidate, "ttl_days", None)
        if self.kind is MemoryKind.WORKING and type(ttl_days) is int and 1 <= ttl_days <= 30:
            return now + timedelta(days=ttl_days)
        return None


class WriteAction(StrEnum):
    IGNORE = "ignore"  # retraction with nothing active to retract
    RETRACT = "retract"
    REINFORCE = "reinforce"  # same key, same value
    REKEY = "rekey"  # same summary under another key is moved here instead of duplicated
    INSERT = "insert"


@dataclass(frozen=True, slots=True)
class WriteDecision:
    action: WriteAction
    target: Memory | None = None
    superseded: Memory | None = None


def is_sensitive_candidate(candidate: MemoryCandidate) -> bool:
    metadata = " ".join((candidate.predicate, *candidate.tags, *candidate.related_entities))
    text = "\n".join((candidate.summary, candidate.source_excerpt, candidate.object_text, metadata))
    return contains_sensitive_pattern(text) or contains_sensitive_pattern(metadata.replace("_", " "))


def admit_memory_candidate(
    candidate: MemoryCandidate, *, user_id: int, guild_id: int | None, channel_id: int | None,
    source_message_id: int | None, visibility: MemoryVisibility | str | None = None,
) -> MemoryWrite:
    """Resolve scope and fact key; raises ``ValueError`` for guild-only visibility outside a guild."""
    requested = (
        getattr(candidate, "suggested_visibility", _PRIVATE)
        if visibility is None and guild_id is not None
        else visibility or _PRIVATE
    )
    resolved = validate_memory_visibility_context(requested, guild_id=guild_id)
    kind = coerce_enum(MemoryKind, getattr(candidate, "memory_kind", None), MemoryKind.FACT)
    return MemoryWrite(
        candidate=candidate, user_id=user_id, guild_id=guild_id, channel_id=channel_id,
        source_message_id=source_message_id, visibility=resolved, kind=kind,
        operation=coerce_enum(MemoryOperation, getattr(candidate, "operation", None), MemoryOperation.UPSERT),
        subject_key=build_subject_key(user_id=user_id, guild_id=guild_id, kind=kind, visibility=resolved.value),
        predicate=str(getattr(candidate, "predicate", "") or "general_fact")[:MAX_PREDICATE_CHARS],
        object_text=str(getattr(candidate, "object_text", "") or candidate.summary).strip()[:MAX_OBJECT_TEXT_CHARS],
        related_entities=tuple(getattr(candidate, "related_entities", ()) or ())[:MAX_RELATED_ENTITIES],
    )


async def load_write_targets(
    session: AsyncSession, write: MemoryWrite, *, now: datetime,
) -> tuple[Memory | None, Memory | None]:
    """Read the newest active row for the key and, for upserts, a same-summary row under another key.

    One owner-scoped query; the twin can never be the current row, independent of autoflush.
    """
    key_match = and_(Memory.subject_key == write.subject_key, Memory.predicate == write.predicate)
    summary = write.candidate.summary.lower()
    upsert = write.operation is MemoryOperation.UPSERT
    match = or_(key_match, func.lower(Memory.summary) == summary) if upsert else key_match
    rows = (await session.scalars(newest(active_rows(*write.owner_scope(), window_open(now), match)))).all()
    current = next((row for row in rows if write.has_key(row)), None)
    twin = next(
        (row for row in rows if upsert and row is not current and (row.summary or "").lower() == summary), None,
    )
    return current, twin


def _same_value(memory: Memory, object_text: str, summary: str) -> bool:
    existing = " ".join((memory.object_text or memory.summary).casefold().split())
    incoming = " ".join((object_text or summary).casefold().split())
    return bool(existing and incoming and existing == incoming)


def decide_memory_write(write: MemoryWrite, *, current: Memory | None, twin: Memory | None) -> WriteDecision:
    """Pure dedupe/reinforcement/supersession policy over the rows ``load_write_targets`` found."""
    if write.operation is MemoryOperation.RETRACT:
        return WriteDecision(WriteAction.RETRACT, target=current) if current else WriteDecision(WriteAction.IGNORE)
    if current is not None and _same_value(current, write.object_text, write.candidate.summary):
        return WriteDecision(WriteAction.REINFORCE, target=current)
    if twin is not None and twin is not current:
        return WriteDecision(WriteAction.REKEY, target=twin, superseded=current)
    return WriteDecision(WriteAction.INSERT, superseded=current)


def _reinforce(memory: Memory, write: MemoryWrite, now: datetime) -> None:
    candidate = write.candidate
    memory.confidence = min(max(memory.confidence, candidate.confidence) + 0.04, 1.0)
    memory.reinforcement_count = max(memory.reinforcement_count or 1, 1) + 1
    memory.last_confirmed_at = memory.updated_at = now
    memory.source_message_id = write.source_message_id or memory.source_message_id
    memory.source_excerpt = None
    if write.kind is MemoryKind.WORKING:
        memory.expires_at = write.expires_at(now)
    memory.tags = list(dict.fromkeys([*(memory.tags or []), *candidate.tags]))[:MAX_REINFORCED_TAGS]
    memory.related_entities = list(
        dict.fromkeys([*(memory.related_entities or []), *write.related_entities])
    )[:MAX_RELATED_ENTITIES]


async def invalidate_derivatives(
    session: AsyncSession, source: Memory, now: datetime, *, forget: bool = False,
) -> None:
    """Never leave derived text behind when its source is revised or forgotten."""
    # A previously private fact can have historical summaries even after becoming shared.
    if forget or (source.visibility == _PRIVATE and source.memory_kind in (MemoryKind.FACT, MemoryKind.EPISODE)):
        summaries = select(Memory).where(
            Memory.user_id == source.user_id, Memory.memory_kind == MemoryKind.SUMMARY,
        )
        if not forget:
            summaries = summaries.where(Memory.status == MemoryStatus.ACTIVE)
        for summary in await session.scalars(summaries):
            if source.id in (summary.source_memory_ids or []):
                if forget:
                    await session.delete(summary)
                else:
                    close_memory(summary, MemoryStatus.RETRACTED, now)


async def apply_memory_write(
    session: AsyncSession, write: MemoryWrite, decision: WriteDecision, *, now: datetime,
    embedding: list[float] | None, embedding_model: str | None,
) -> Memory | None:
    """Apply one decision with a single flush; returns the affected row."""
    action, row = decision.action, decision.target
    if action is WriteAction.IGNORE:
        return None
    if decision.superseded is not None:
        await invalidate_derivatives(session, decision.superseded, now)
        close_memory(decision.superseded, MemoryStatus.SUPERSEDED, now)
    if action is WriteAction.INSERT:
        candidate = write.candidate
        return await insert_memory(
            session, now, guild_id=write.guild_id, channel_id=write.channel_id, user_id=write.user_id,
            source_message_id=write.source_message_id, visibility=write.visibility.value,
            category=candidate.category, memory_kind=write.kind.value, subject_key=write.subject_key,
            predicate=write.predicate, object_text=write.object_text, summary=candidate.summary,
            tags=candidate.tags, embedding=embedding,
            embedding_model=embedding_model, confidence=candidate.confidence, consolidation_count=0,
            related_entities=list(write.related_entities),
            supersedes_id=None if decision.superseded is None else decision.superseded.id,
            expires_at=write.expires_at(now),
        )
    assert row is not None
    if action is WriteAction.RETRACT:
        await invalidate_derivatives(session, row, now)
        close_memory(row, MemoryStatus.RETRACTED, now)
    elif action is WriteAction.REINFORCE:
        if write.candidate.summary and row.summary != write.candidate.summary:
            await invalidate_derivatives(session, row, now)
            row.summary = write.candidate.summary
            row.embedding = embedding
            row.embedding_model = embedding_model if embedding else None
        row.object_text = write.object_text or row.object_text
        _reinforce(row, write, now)
    else:  # REKEY: the twin already matches owner, visibility, kind and active status.
        await invalidate_derivatives(session, row, now)
        row.subject_key = write.subject_key
        row.predicate = write.predicate
        row.object_text = write.object_text
        if embedding and row.embedding is None:
            row.embedding = embedding
            row.embedding_model = embedding_model
        _reinforce(row, write, now)
    await session.flush()
    return row
