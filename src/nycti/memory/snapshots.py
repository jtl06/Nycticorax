"""Build bounded prompt views from this request's authorized recall candidates, never a second store."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
import math
import re
from typing import Any

from nycti.timezones import as_utc
from nycti.db.models import Memory
from nycti.memory.filtering import contains_sensitive_pattern
from nycti.memory.lifecycle import (
    PINNED_TAGS,
    MemoryKind,
    memory_kind_value,
    memory_tag_set,
    valid_summary_ids,
)
from nycti.memory.queries import MemoryAccess
from nycti.memory.visibility import GUILD_VISIBLE_MEMORY_SCOPES, MemoryVisibility

USER_SNAPSHOT_SCOPE = "user"
GUILD_SNAPSHOT_SCOPE = "guild"
MAX_USER_SNAPSHOT_ITEMS = 12
MAX_GUILD_SNAPSHOT_ITEMS = 8
_HIGH_VALUE_CATEGORIES = frozenset({"identity", "preference", "project", "relationship"})
_ALWAYS_CORE_TAGS = PINNED_TAGS | {"inside_joke", "catchphrase", "emoji_meaning", "server_convention"}
_TYPED_MARKET_PREFIXES = ("stock_ticker_interest_", "shared_market_report_ticker_")
_NORMALIZE_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True, slots=True)
class MemorySnapshotBuild:
    content_md: str
    source_memory_ids: tuple[int, ...]

    @property
    def item_count(self) -> int:
        return len(self.source_memory_ids)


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


def prompt_snapshot(
    memories: list[Memory], *, user_id: int, guild_id: int | None, now: datetime,
    user_max_chars: int, guild_max_chars: int,
) -> MemorySnapshotBlocks:
    """Private prompt facts are guild-bound. Neither view may surface historical rows."""
    private = MemoryAccess(user_id, guild_id, frozenset({MemoryVisibility.PRIVATE}), private_guild_bound=True)
    shared = MemoryAccess(None, guild_id, GUILD_VISIBLE_MEMORY_SCOPES)
    user = build_memory_snapshot(
        (m for m in memories if private.admits(m, now)), scope_type=USER_SNAPSHOT_SCOPE,
        max_chars=user_max_chars, max_items=MAX_USER_SNAPSHOT_ITEMS, now=now,
    )
    guild = build_memory_snapshot(
        (m for m in memories if shared.admits(m, now)), scope_type=GUILD_SNAPSHOT_SCOPE,
        max_chars=guild_max_chars, max_items=MAX_GUILD_SNAPSHOT_ITEMS, now=now,
    )
    return MemorySnapshotBlocks(user.content_md, guild.content_md, user.item_count + guild.item_count)


def build_memory_snapshot(
    memories: Iterable[Any],
    *,
    scope_type: str,
    max_chars: int,
    max_items: int | None = None,
    now: datetime | None = None,
) -> MemorySnapshotBuild:
    """Rank and bound rows the access policy already admitted; never deletes durable memories."""
    current_time = as_utc(now or datetime.now(timezone.utc))
    candidates = [memory for memory in memories if _safe_summary(memory)]
    valid = valid_summary_ids(candidates, current_time)
    compact_candidates = [
        memory for memory in candidates if _is_core_snapshot_memory(memory)
        and (memory_kind_value(memory) != MemoryKind.SUMMARY or getattr(memory, "id") in valid)
    ]
    compact_candidates.sort(
        key=lambda memory: (
            -memory_snapshot_score(memory, now=current_time),
            -_timestamp(getattr(memory, "updated_at", None)),
            -int(getattr(memory, "id", 0)),
        )
    )

    lines: list[str] = []
    source_ids: list[int] = []
    normalized_seen: set[str] = set()
    covered_ids: set[int] = set()
    for memory in compact_candidates:
        memory_id = int(getattr(memory, "id"))
        sources = getattr(memory, "source_memory_ids") if memory_id in valid else ()
        if memory_id in covered_ids or covered_ids.intersection(sources):
            continue
        summary = " ".join(str(getattr(memory, "summary", "")).split())
        normalized = _NORMALIZE_RE.sub(" ", summary.casefold()).strip()
        if not normalized or normalized in normalized_seen:
            continue
        line = _render_snapshot_line(memory, scope_type=scope_type, summary=summary)
        if len("\n".join([*lines, line])) > max_chars:
            continue
        lines.append(line)
        normalized_seen.add(normalized)
        source_ids.append(memory_id)
        source_ids.extend(sources)
        covered_ids.add(memory_id)
        covered_ids.update(sources)
        if max_items is not None and len(lines) >= max(max_items, 1):
            break
    return MemorySnapshotBuild("\n".join(lines), tuple(dict.fromkeys(source_ids)))


def memory_snapshot_score(memory: object, *, now: datetime) -> float:
    """Rank prompt residency; this score never controls durable deletion."""
    score = max(0.0, min(float(getattr(memory, "confidence", 0.0) or 0.0), 1.0)) * 50
    score += {
        MemoryKind.WORKING.value: 42,
        MemoryKind.LORE.value: 34,
        MemoryKind.SUMMARY.value: 30,
        MemoryKind.FACT.value: 24,
        MemoryKind.EPISODE.value: 8,
    }.get(memory_kind_value(memory), 4)
    if str(getattr(memory, "category", "") or "").casefold() in _HIGH_VALUE_CATEGORIES:
        score += 12
    if memory_tag_set(memory) & PINNED_TAGS:
        score += 18
    reinforcement_count = max(int(getattr(memory, "reinforcement_count", 1) or 1), 1)
    times_retrieved = max(int(getattr(memory, "times_retrieved", 0) or 0), 0)
    score += min(math.log2(reinforcement_count + 1) * 10, 30)
    score += min(math.log2(times_retrieved + 1) * 2, 6)
    activity_at = (
        getattr(memory, "last_confirmed_at", None)
        or getattr(memory, "updated_at", None)
        or getattr(memory, "created_at", None)
    )
    score += _recency_bonus(activity_at, now=now, maximum=24, horizon_days=365)
    score += _recency_bonus(getattr(memory, "last_retrieved_at", None), now=now, maximum=4, horizon_days=120)
    return score


def _safe_summary(memory: object) -> bool:
    summary = str(getattr(memory, "summary", "") or "").strip()
    return bool(summary) and not contains_sensitive_pattern(summary)


def _is_core_snapshot_memory(memory: object) -> bool:
    if str(getattr(memory, "predicate", "") or "").startswith(_TYPED_MARKET_PREFIXES):
        return False
    kind = memory_kind_value(memory)
    category = str(getattr(memory, "category", "") or "").casefold()
    reinforcement_count = max(int(getattr(memory, "reinforcement_count", 1) or 1), 1)
    return (
        kind in {MemoryKind.SUMMARY.value, MemoryKind.WORKING.value}
        or bool(memory_tag_set(memory) & _ALWAYS_CORE_TAGS)
        or (kind == MemoryKind.FACT.value and category in _HIGH_VALUE_CATEGORIES)
        or (reinforcement_count >= 2 and (kind == MemoryKind.LORE.value or category in {"project", "plan"}))
    )


def _render_snapshot_line(memory: Any, *, scope_type: str, summary: str) -> str:
    category = str(getattr(memory, "category", "general") or "general")
    metadata = f"{memory_kind_value(memory)}; {category}"
    if scope_type == GUILD_SNAPSHOT_SCOPE:
        metadata = f"{memory.visibility}; owner_user_id={int(memory.user_id)}; {metadata}"
    return f"- [{metadata}] {summary}"


def _recency_bonus(value: datetime | None, *, now: datetime, maximum: float, horizon_days: float) -> float:
    if value is None:
        return 0.0
    age_days = max((now - as_utc(value)).total_seconds() / 86400, 0.0)
    return maximum * max(1.0 - age_days / horizon_days, 0.0)


def _timestamp(value: datetime | None) -> float:
    return as_utc(value).timestamp() if value is not None else 0.0
