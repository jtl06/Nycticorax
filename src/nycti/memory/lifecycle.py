"""The stored row is the unit of validity, correction and summary provenance."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
import math
import re
from typing import Any, TypeGuard, TypeVar

from sqlalchemy import Row, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from nycti.db.models import Memory
from nycti.memory.filtering import contains_sensitive_pattern
from nycti.memory.visibility import MemoryVisibility
from nycti.timezones import as_utc


class MemoryKind(StrEnum):
    FACT = "fact"
    EPISODE = "episode"
    WORKING = "working"
    SUMMARY = "summary"
    LORE = "lore"


class MemoryStatus(StrEnum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    RETRACTED = "retracted"
    EXPIRED = "expired"
    CONSOLIDATED = "consolidated"


class MemoryOperation(StrEnum):
    UPSERT = "upsert"
    RETRACT = "retract"


HISTORY_STATUSES = (MemoryStatus.SUPERSEDED, MemoryStatus.RETRACTED, MemoryStatus.CONSOLIDATED)
SUMMARY_SOURCES = (MemoryKind.FACT, MemoryKind.EPISODE)
PINNED_TAGS = frozenset({"explicit", "corrected", "pinned"})
MAX_RELATED_ENTITIES = 6
MAX_PREDICATE_CHARS = 64
_KEY_PART_RE = re.compile(r"[^a-z0-9]+")
_DEEP_MEMORY_TERMS = frozenset(
    "memory memories remember remembered history before previously relationship relationships "
    "list watchlist lore traditions jokes".split()
)
_PERSONAL_MEMORY_TERMS = frozenset("i im me my mine we our again prefer favorite project plan goal".split())
_HISTORY_TERMS = frozenset("before previously history used former".split())


@dataclass(frozen=True, slots=True)
class MemoryRetrievalPlan:
    limit: int
    include_history: bool


def build_memory_retrieval_plan(prompt: str, *, maximum: int) -> MemoryRetrievalPlan:
    # Relevance tokenization removes pronouns, which matter for the recall budget.
    tokens = set(re.findall(r"[a-z]+", prompt.casefold()))
    budget = maximum if tokens & _DEEP_MEMORY_TERMS else 4 if tokens & _PERSONAL_MEMORY_TERMS else 2
    return MemoryRetrievalPlan(max(1, min(budget, maximum)), bool(tokens & _HISTORY_TERMS))


_E = TypeVar("_E", bound=StrEnum)


def coerce_enum(enum_type: type[_E], value: object, default: _E) -> _E:
    try:
        return enum_type(str(value))
    except ValueError:
        return default


def normalize_predicate(value: object, *, fallback: str) -> str:
    key = _KEY_PART_RE.sub("_", str(value or "").lower()).strip("_")
    if not key:
        key = _KEY_PART_RE.sub("_", fallback.lower()).strip("_")
    return key[:MAX_PREDICATE_CHARS] or "general_fact"


def normalize_related_entities(values: object) -> tuple[str, ...]:
    if not isinstance(values, list):
        return ()
    entities: list[str] = []
    for value in values:
        if not isinstance(value, str) or contains_sensitive_pattern(value.replace("_", " ")):
            continue
        entity = _KEY_PART_RE.sub("_", value.lower()).strip("_")[:64]
        if entity and entity not in entities:
            entities.append(entity)
        if len(entities) == MAX_RELATED_ENTITIES:
            break
    return tuple(entities)


def subject_key(row: Memory) -> str:
    if row.visibility == MemoryVisibility.PRIVATE or row.guild_id is None:
        return f"user:{row.user_id}"
    guild = f"guild:{row.guild_id}"
    return guild if row.memory_kind == MemoryKind.LORE else f"{guild}:user:{row.user_id}"


def new_memory(now: datetime, **fields: object) -> Memory:
    """Common initialization for facts, overviews and migrated rows. Never copy raw evidence."""
    row = Memory(status=MemoryStatus.ACTIVE.value, updated_at=now, **fields)
    row.subject_key = subject_key(row)
    row.valid_from = row.valid_from or now
    row.last_confirmed_at = row.last_confirmed_at or now
    return row


def close_memory(row: Memory, status: MemoryStatus, now: datetime) -> None:
    row.status = status.value
    row.valid_until = row.updated_at = now


async def invalidate_derivatives(
    session: AsyncSession, source: Memory, now: datetime, *, forget: bool = False,
) -> None:
    """Forgetting also erases historical overviews of formerly private facts."""
    if not forget and (source.visibility != MemoryVisibility.PRIVATE or source.memory_kind not in SUMMARY_SOURCES):
        return
    stmt = select(Memory).options(load_only(Memory.source_memory_ids)).where(
        Memory.user_id == source.user_id, Memory.memory_kind == MemoryKind.SUMMARY,
    )
    if not forget:
        stmt = stmt.where(Memory.status == MemoryStatus.ACTIVE)
    for overview in await session.scalars(stmt):
        if source.id in (overview.source_memory_ids or ()):
            if forget:
                await session.delete(overview)
            else:
                close_memory(overview, MemoryStatus.RETRACTED, now)


def memory_is_recallable(row: Memory | Row[Any], *, now: datetime, include_history: bool = False) -> bool:
    """Closed history ignores valid_until, but never an explicit TTL or future start."""
    current = as_utc(now)
    if row.valid_from is not None and as_utc(row.valid_from) > current:
        return False
    if row.expires_at is not None and as_utc(row.expires_at) <= current:
        return False
    if row.status != MemoryStatus.ACTIVE:
        return include_history and row.status in HISTORY_STATUSES
    return row.valid_until is None or as_utc(row.valid_until) > current


def valid_working_ttl(days: object) -> TypeGuard[int]:
    return type(days) is int and 1 <= days <= 30


def valid_source_ids(ids: object) -> TypeGuard[list[int] | tuple[int, ...]]:
    return (
        isinstance(ids, (list, tuple)) and 2 <= len(ids) <= 12
        and all(type(i) is int and i > 0 for i in ids) and len(set(ids)) == len(ids)
    )


def supported_memories(rows: list[Memory], now: datetime) -> Iterator[Memory]:
    """Only a current, private overview with all sources in this particular view is usable."""
    sources = {
        (row.user_id, row.id) for row in rows
        if row.visibility == MemoryVisibility.PRIVATE and row.memory_kind in SUMMARY_SOURCES
        and memory_is_recallable(row, now=now)
    }
    for row in rows:
        if row.memory_kind != MemoryKind.SUMMARY:
            yield row
        elif (row.visibility == MemoryVisibility.PRIVATE and memory_is_recallable(row, now=now)
              and valid_source_ids(row.source_memory_ids)
              and all((row.user_id, key) in sources for key in row.source_memory_ids)):
            yield row


def covered_ids(row: Memory) -> tuple[int, ...]:
    return (row.id, *(row.source_memory_ids or ())) if row.memory_kind == MemoryKind.SUMMARY else (row.id,)


def memory_tag_set(row: Memory) -> set[str]:
    return {str(tag).casefold() for tag in getattr(row, "tags", None) or ()}


def recall_labels(row: Memory) -> str:
    """Carry the same interpretation into snapshots, ranked matches and explicit recall."""
    tags = memory_tag_set(row)
    labels = []
    if "inside_joke" in tags:
        labels.append("inside joke, not a fact")
    elif "catchphrase" in tags:
        labels.append("catchphrase")
    elif "emoji_meaning" in tags:
        labels.append("emoji meaning")
    if "corrected" in tags:
        labels.append("corrected")
    if getattr(row, "memory_kind", None) == MemoryKind.WORKING:
        if row.category in {"project", "plan"}:
            labels.append("temporary topic")
        if expires := getattr(row, "expires_at", None):
            labels.append(f"expires={as_utc(expires):%Y-%m-%d %H:%M} UTC")
    if getattr(row, "memory_kind", None) == MemoryKind.EPISODE:
        labels.append("decision")
    if labels:
        if confirmed := getattr(row, "last_confirmed_at", None):
            labels.append(f"confirmed={as_utc(confirmed):%Y-%m-%d}")
    return "".join(f"; {label}" for label in labels)


def effective_memory_confidence(
    memory: Memory, *, now: datetime | None = None, half_life_days: int = 365,
) -> float:
    current = as_utc(now or datetime.now(timezone.utc))
    confirmed = memory.last_confirmed_at or memory.valid_from or memory.created_at or current
    age_days = max((current - as_utc(confirmed)).total_seconds() / 86_400, 0.0)
    half_life = max(half_life_days, 1)
    if memory.memory_kind == MemoryKind.WORKING:
        half_life = min(half_life, 14)
    elif memory.memory_kind == MemoryKind.EPISODE:
        half_life = min(half_life, 120)
    elif memory.memory_kind in {MemoryKind.SUMMARY, MemoryKind.LORE}:
        half_life = max(half_life, 540)
    if (memory.category or "").casefold() in {"plan", "routine"} and not memory_tag_set(memory) & PINNED_TAGS:
        half_life = min(half_life, 120)
    bonus = min(math.log2(max(memory.reinforcement_count or 1, 1)) * 0.025, 0.12)
    confidence = min(max(memory.confidence or 0.0, 0.0), 1.0)
    return min(confidence * 0.5 ** (age_days / half_life) + bonus, 1.0)
