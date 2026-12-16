from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
import math
import re
from typing import Any, Iterable, TypeGuard, TypeVar

from nycti.timezones import as_utc
from nycti.memory.filtering import contains_sensitive_pattern, tokenize

_E = TypeVar("_E", bound=StrEnum)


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


ACTIVE_MEMORY_STATUS = MemoryStatus.ACTIVE.value
# Closed rows that were once true and may be recalled as history; ``expired`` rows never are.
HISTORY_STATUSES = tuple(
    status.value for status in (MemoryStatus.SUPERSEDED, MemoryStatus.RETRACTED, MemoryStatus.CONSOLIDATED)
)
PINNED_TAGS = frozenset({"explicit", "corrected", "pinned"})
MAX_RELATED_ENTITIES = 6
MAX_ENTITY_CHARS = 64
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


def build_memory_retrieval_plan(
    prompt: str,
    *,
    maximum: int,
) -> MemoryRetrievalPlan:
    """Choose a small context budget from the request, never above configuration."""

    bounded_maximum = max(1, maximum)
    # Relevance tokenization removes pronouns, which matter for the recall budget.
    tokens = set(re.findall(r"[a-z]+", prompt.casefold()))
    if tokens.intersection(_DEEP_MEMORY_TERMS):
        limit = bounded_maximum
    elif tokens.intersection(_PERSONAL_MEMORY_TERMS):
        limit = min(bounded_maximum, 4)
    else:
        limit = min(bounded_maximum, 2)
    return MemoryRetrievalPlan(
        limit=limit,
        include_history=bool(tokens & _HISTORY_TERMS),
    )


def normalize_memory_kind(value: object, *, category: str) -> MemoryKind:
    cleaned = str(value or "").strip().lower()
    if category == "lore":
        return MemoryKind.LORE
    try:
        kind = MemoryKind(cleaned)
    except ValueError:
        return MemoryKind.FACT
    if kind in {MemoryKind.LORE, MemoryKind.SUMMARY}:
        return MemoryKind.FACT
    return kind


def coerce_enum(enum_type: type[_E], value: object, default: _E) -> _E:
    """Parse a stored or model-supplied enum value, failing closed to ``default``."""
    if isinstance(value, enum_type):
        return value
    try:
        return enum_type(str(value))
    except ValueError:
        return default


def normalize_memory_operation(value: object) -> MemoryOperation:
    return coerce_enum(MemoryOperation, str(value or "").strip().lower(), MemoryOperation.UPSERT)


def memory_kind_value(memory: object) -> str:
    return str(getattr(memory, "memory_kind", MemoryKind.FACT.value) or MemoryKind.FACT.value)


def memory_tag_set(memory: object) -> set[str]:
    return {str(tag).casefold() for tag in (getattr(memory, "tags", None) or [])}


def close_memory(memory: Any, status: MemoryStatus, now: datetime) -> None:
    """End a row's validity window without deleting its history."""
    memory.status = status.value
    memory.valid_until = memory.updated_at = now


def active_memory_fields(now: datetime, **fields: object) -> dict[str, object]:
    """Shared defaults for every newly written active memory row."""
    return {
        "status": ACTIVE_MEMORY_STATUS,
        "reinforcement_count": 1,
        "valid_from": now,
        "last_confirmed_at": now,
        "updated_at": now,
        **fields,
    }


def normalize_predicate(value: object, *, fallback: str) -> str:
    cleaned = _normalize_key_part(str(value or ""))
    if not cleaned:
        cleaned = _normalize_key_part(fallback)
    return cleaned[:MAX_PREDICATE_CHARS] or "general_fact"


def normalize_related_entities(values: object) -> tuple[str, ...]:
    if not isinstance(values, list):
        return ()
    normalized: list[str] = []
    for value in values:
        if not isinstance(value, str) or contains_sensitive_pattern(value.replace("_", " ")):
            continue
        cleaned = " ".join(value.split())
        if not cleaned:
            continue
        entity = _normalize_key_part(cleaned)[:MAX_ENTITY_CHARS]
        if entity and entity not in normalized:
            normalized.append(entity)
        if len(normalized) >= MAX_RELATED_ENTITIES:
            break
    return tuple(normalized)


def build_subject_key(
    *,
    user_id: int,
    guild_id: int | None,
    kind: MemoryKind,
    visibility: str,
) -> str:
    if kind is MemoryKind.LORE and visibility != "private" and guild_id is not None:
        return f"guild:{guild_id}"
    if visibility != "private" and guild_id is not None:
        return f"guild:{guild_id}:user:{user_id}"
    return f"user:{user_id}"


def effective_memory_confidence(
    memory: object,
    *,
    now: datetime | None = None,
    half_life_days: int = 365,
) -> float:
    current = as_utc(now or datetime.now(timezone.utc))
    confidence = min(max(float(getattr(memory, "confidence", 0.0) or 0.0), 0.0), 1.0)
    confirmed_at = (
        getattr(memory, "last_confirmed_at", None)
        or getattr(memory, "valid_from", None)
        or getattr(memory, "created_at", None) or current
    )
    age_days = max((current - as_utc(confirmed_at)).total_seconds() / 86_400, 0.0)
    kind = memory_kind_value(memory)
    effective_half_life = max(half_life_days, 1)
    if kind == MemoryKind.WORKING.value:
        effective_half_life = min(effective_half_life, 14)
    elif kind == MemoryKind.EPISODE.value:
        effective_half_life = min(effective_half_life, 120)
    elif kind in {MemoryKind.SUMMARY.value, MemoryKind.LORE.value}:
        effective_half_life = max(effective_half_life, 540)
    category = str(getattr(memory, "category", "") or "").casefold()
    if category in {"plan", "routine"} and not memory_tag_set(memory) & PINNED_TAGS:
        effective_half_life = min(effective_half_life, 120)
    decay = math.pow(0.5, age_days / effective_half_life)
    reinforcement_count = max(int(getattr(memory, "reinforcement_count", 1) or 1), 1)
    reinforcement_bonus = min(math.log2(reinforcement_count) * 0.025, 0.12)
    return min(confidence * decay + reinforcement_bonus, 1.0)


def memory_is_recallable(
    memory: object, *, now: datetime | None = None, include_history: bool = False,
) -> bool:
    """History can include closed facts, but never before their start or past their TTL."""
    current = as_utc(now or datetime.now(timezone.utc))
    valid_from = getattr(memory, "valid_from", None)
    expires_at = getattr(memory, "expires_at", None)
    if valid_from is not None and as_utc(valid_from) > current:
        return False
    if expires_at is not None and as_utc(expires_at) <= current:
        return False
    status = getattr(memory, "status", ACTIVE_MEMORY_STATUS)
    if status != ACTIVE_MEMORY_STATUS:
        return include_history and status in HISTORY_STATUSES
    valid_until = getattr(memory, "valid_until", None)
    return valid_until is None or as_utc(valid_until) > current


def valid_working_ttl(days: object) -> TypeGuard[int]:
    return type(days) is int and 1 <= days <= 30


def valid_source_ids(ids: object) -> TypeGuard[list[int] | tuple[int, ...]]:
    return (
        isinstance(ids, (list, tuple)) and 2 <= len(ids) <= 12
        and all(type(i) is int and i > 0 for i in ids) and len(set(ids)) == len(ids)
    )


def valid_summary_ids(memories: Iterable[object], now: datetime) -> set[int]:
    """A derived summary is usable only while all of its private sources are still valid."""
    sources: set[tuple[int, int]] = set()
    summaries = []
    for memory in memories:
        kind = memory_kind_value(memory)
        if kind not in (MemoryKind.FACT, MemoryKind.EPISODE, MemoryKind.SUMMARY):
            continue
        owner, row_id = getattr(memory, "user_id", None), getattr(memory, "id", None)
        if (owner is None or row_id is None or getattr(memory, "visibility", None) != "private"
                or not memory_is_recallable(memory, now=now)):
            continue
        if kind == MemoryKind.SUMMARY:
            summaries.append((owner, row_id, getattr(memory, "source_memory_ids", None)))
        else:
            sources.add((owner, row_id))
    return {
        row_id for owner, row_id, ids in summaries
        if valid_source_ids(ids) and all((owner, i) in sources for i in ids)
    }


def memory_entity_overlap(query: str, entities: Iterable[str]) -> float:
    query_tokens = set(tokenize(query))
    if not query_tokens:
        return 0.0
    entity_tokens = set(tokenize(" ".join(entities)))
    if not entity_tokens:
        return 0.0
    return len(query_tokens.intersection(entity_tokens)) / max(len(entity_tokens), 1)


def _normalize_key_part(value: str) -> str:
    return _KEY_PART_RE.sub("_", value.strip().lower()).strip("_")
