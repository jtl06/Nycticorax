"""Build bounded prompt views from this request's authorized recall candidates, never a second store."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
import re

from nycti.timezones import as_utc
from nycti.db.models import Memory
from nycti.memory.filtering import TICKER_PREFIXES, contains_sensitive_pattern
from nycti.memory.lifecycle import PINNED_TAGS, MemoryKind, covered_ids, memory_tag_set, recall_labels, supported_memories
from nycti.memory.queries import MemoryAccess
from nycti.memory.visibility import MemoryVisibility

USER_SNAPSHOT_SCOPE = "user"
GUILD_SNAPSHOT_SCOPE = "guild"
MAX_USER_SNAPSHOT_ITEMS = 12
MAX_GUILD_SNAPSHOT_ITEMS = 8
_HIGH_VALUE_CATEGORIES = frozenset({"identity", "preference", "project", "relationship"})
_KIND_BONUS: dict[str, int] = {
    MemoryKind.WORKING: 42, MemoryKind.LORE: 34, MemoryKind.SUMMARY: 30,
    MemoryKind.FACT: 24, MemoryKind.EPISODE: 8,
}
_ALWAYS_CORE_TAGS = PINNED_TAGS | {"inside_joke", "catchphrase", "emoji_meaning", "server_convention"}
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
    user_max_chars: int, guild_max_chars: int, matches: Iterable[Memory] = (),
) -> MemorySnapshotBlocks:
    """Filter before checking summary provenance: a hit or a foreign source also excludes its overview."""
    access = MemoryAccess(user_id, guild_id, private_guild_bound=True)
    covered = {key for row in matches for key in covered_ids(row)}
    private: list[Memory] = []
    shared: list[Memory] = []
    for row in memories:
        if row.id not in covered and (scope := access.visible_scope(row, now)):
            (private if scope is MemoryVisibility.PRIVATE else shared).append(row)
    user = build_memory_snapshot(
        private, scope_type=USER_SNAPSHOT_SCOPE, max_chars=user_max_chars, max_items=MAX_USER_SNAPSHOT_ITEMS, now=now,
    )
    guild = build_memory_snapshot(
        shared, scope_type=GUILD_SNAPSHOT_SCOPE, max_chars=guild_max_chars, max_items=MAX_GUILD_SNAPSHOT_ITEMS, now=now,
    )
    return MemorySnapshotBlocks(user.content_md, guild.content_md, user.item_count + guild.item_count)


def build_memory_snapshot(
    memories: Iterable[Memory], *, scope_type: str, max_chars: int, max_items: int | None = None,
    now: datetime | None = None,
) -> MemorySnapshotBuild:
    """Rank and bound an already authorized view, never deleting durable memories."""
    now = as_utc(now or datetime.now(timezone.utc))
    candidates = [row for row in memories if row.summary.strip() and not contains_sensitive_pattern(row.summary)]
    available = list(supported_memories(candidates, now))
    # Leave room for one recent private decision, even on a terse callback
    # without a lexical match. Reading it again does not restart the window.
    decision = max(
        (row for row in available if scope_type == USER_SNAPSHOT_SCOPE
         and row.memory_kind == MemoryKind.EPISODE and row.category in {"plan", "project"}
         and not (row.predicate or "").startswith(TICKER_PREFIXES)
         and now - timedelta(days=7) <= as_utc(row.last_confirmed_at or row.created_at) <= now),
        key=lambda row: (_timestamp(row.last_confirmed_at or row.created_at), row.id), default=None,
    )
    ranked = sorted(
        (row for row in available if row is decision or _is_core_snapshot_memory(row)),
        key=lambda row: (memory_snapshot_score(row, now=now), _timestamp(row.updated_at), row.id),
        reverse=True,
    )
    lines: list[str] = []
    seen: set[str] = set()
    covered: dict[int, None] = {}
    for row in ranked:
        ids = covered_ids(row)
        if not covered.keys().isdisjoint(ids):
            continue
        summary = " ".join(row.summary.split())
        normalized = _NORMALIZE_RE.sub(" ", summary.casefold()).strip()
        if not normalized or normalized in seen:
            continue
        metadata = f"{row.memory_kind}; {row.category or 'general'}{recall_labels(row)}"
        if scope_type == GUILD_SNAPSHOT_SCOPE:
            metadata = f"{row.visibility}; owner_user_id={row.user_id}; {metadata}"
        line = f"- [{metadata}] {summary}"
        if len(line) > max_chars:
            continue
        max_chars -= len(line) + 1  # Reserve the separator before the next bullet.
        lines.append(line)
        seen.add(normalized)
        covered.update(dict.fromkeys(ids))
        if max_items is not None and len(lines) >= max_items:
            break
    return MemorySnapshotBuild("\n".join(lines), tuple(covered))


def memory_snapshot_score(memory: Memory, *, now: datetime) -> float:
    """Rank prompt residency; this score never controls durable deletion."""
    score = max(0.0, min(memory.confidence or 0.0, 1.0)) * 50
    score += _KIND_BONUS.get(memory.memory_kind, 4)
    if (memory.category or "").casefold() in _HIGH_VALUE_CATEGORIES:
        score += 12
    if memory_tag_set(memory) & PINNED_TAGS:
        score += 18
    score += min(math.log2(max(memory.reinforcement_count or 1, 1) + 1) * 10, 30)
    score += min(math.log2(max(memory.times_retrieved or 0, 0) + 1) * 2, 6)
    activity = memory.last_confirmed_at or memory.updated_at or memory.created_at
    score += _recency_bonus(activity, now=now, maximum=24, horizon_days=365)
    score += _recency_bonus(memory.last_retrieved_at, now=now, maximum=4, horizon_days=120)
    return score


def _is_core_snapshot_memory(memory: Memory) -> bool:
    if (memory.predicate or "").startswith(TICKER_PREFIXES):
        return False
    kind, category = memory.memory_kind, (memory.category or "").casefold()
    return (
        kind in {MemoryKind.SUMMARY, MemoryKind.WORKING}
        or bool(memory_tag_set(memory) & _ALWAYS_CORE_TAGS)
        or (kind == MemoryKind.FACT and category in _HIGH_VALUE_CATEGORIES)
        or ((memory.reinforcement_count or 1) >= 2 and (kind == MemoryKind.LORE or category in {"project", "plan"}))
    )


def _recency_bonus(value: datetime | None, *, now: datetime, maximum: float, horizon_days: float) -> float:
    if value is None:
        return 0.0
    age_days = max((now - as_utc(value)).total_seconds() / 86400, 0.0)
    return maximum * max(1.0 - age_days / horizon_days, 0.0)


def _timestamp(value: datetime | None) -> float:
    return as_utc(value).timestamp() if value is not None else 0.0
