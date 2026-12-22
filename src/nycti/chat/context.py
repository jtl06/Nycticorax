from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import chain
from typing import Any, TypeVar

from nycti.db.models import Memory
from nycti.formatting import format_current_date_context, format_current_datetime_context
from nycti.llm.types import EmbeddingResult
from nycti.member_aliases import (
    MatchedMemberAlias,
    MatchedMemberIdentity,
    format_member_reference_block,
    member_alias_matches,
    member_identity_names,
)
from nycti.memory.lifecycle import build_memory_retrieval_plan, recall_labels
from nycti.memory.visibility import is_member_fact
from nycti.memory.watchlists import watchlist_order
from nycti.procedures.service import format_procedure_matches
from nycti.timing import elapsed_ms

T = TypeVar("T")

MAX_RELATED_MEMORY_USERS = 3
CHANNEL_SEND_HINT_RE = re.compile(
    r"\b(?:send|post|announce)\b.{0,80}\b(?:channel|chan|#|in|to)\b",
    re.IGNORECASE | re.DOTALL,
)
DATETIME_RELEVANCE_RE = re.compile(
    r"\b(?:today|tomorrow|yesterday|tonight|current|currently|latest|recent|now|"
    r"this\s+(?:week|month|year)|next\s+(?:week|month|year)|date|time|schedule|"
    r"remind|news|market|stock|price|earnings|weather)\b",
    re.IGNORECASE,
)
MEMORY_RELEVANCE_RE = re.compile(
    r"\b(?:i|i'm|im|me|my|mine|we|our|us|remember|again|prefer|favorite|recommend|"
    r"should\s+i|job|work|project|plan|goal|hobby|like|dislike|lore|traditions|inside jokes?)\b",
    re.IGNORECASE,
)
# Only standalone basket requests require complete coverage. A mention inside
# a comparison, ranking or follow-up does not imply a quote for every symbol.
WATCHLIST_REPORT_RE = re.compile(
    r"(?:quote|price)\s+(?:my|our)\s+(?:watchlist|stocks?|portfolio)|"
    r"(?:how(?:'?s|\s+are)\s+)?stocks?\s+(?:i|we)\s+(?:care(?:\s+about)?|follow|track)|"
    r"(?:(?:my|our)\s+)?(?:watchlist|portfolio)\s+(?:update|report|today|now)|"
    r"(?:stock|overnight|premarket|after[- ]hours?|24[- ]hour)\s+report|"
    r"(?:(?:my|our)\s+)?(?:stocks?|portfolio)|watchlist",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class PreparedChatContext:
    current_datetime_text: str
    memories_block: str = ""
    personal_profile_block: str = ""
    channel_alias_block: str = ""
    member_alias_block: str = ""
    mentioned_user_memories_block: str = ""
    memory_snapshot_block: str = ""
    memory_snapshot_source_count: int = 0
    market_watchlist_block: str = ""
    market_watchlist_symbols: tuple[str, ...] = ()
    memory_enabled: bool = False
    retrieved_memories: list[Memory] = field(default_factory=list)
    memory_retrieval_ms: int = 0
    procedure_memory_block: str = ""
    procedure_memory_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class MemberContext:
    aliases: list[MatchedMemberAlias]
    identities: list[MatchedMemberIdentity]
    related_user_ids: set[int]


@dataclass(kw_only=True, repr=False, eq=False)
class ChatContextBuilder:
    """Load prompt context sequentially on one short-lived session, timing each stage."""

    memory_service: Any
    channel_alias_service: Any
    member_alias_service: Any
    procedure_memory_service: Any | None = None

    async def resolve_members(
        self, session, *, guild_id: int | None, user_id: int, prompt: str, context_text: str,
        mentioned_user_ids: Iterable[int], include_memories: bool, metrics: dict[str, int] | None,
    ) -> MemberContext:
        aliases: list[MatchedMemberAlias] = []
        identities: list[MatchedMemberIdentity] = []
        if guild_id is not None:
            aliases, identities = await _timed(
                metrics, "ctx_member_refs_ms",
                self.member_alias_service.list_matching_references(session, guild_id=guild_id, text=f"{prompt}\n{context_text}"),
            )
            if metrics is not None:
                metrics.update(ctx_member_alias_ms=0, ctx_member_ids_ms=0)
        if not include_memories:
            return MemberContext(aliases, identities, set())

        # Context-only speakers can supply a display name, not a reason to recall their facts.
        requested = select_related_memory_user_ids(
            current_user_id=user_id,
            mentioned_user_ids=mentioned_user_ids,
            member_aliases=(a for a in aliases if member_alias_matches(a.alias, prompt)),
            member_identities=(
                m for m in identities if any(member_alias_matches(name, prompt) for name in member_identity_names(m))
            ),
        )
        if not requested:
            return MemberContext(aliases, identities, set())
        enabled = await _timed(
            metrics, "ctx_related_auth_ms", self.memory_service.get_enabled_user_ids(session, user_ids=requested),
        )
        return MemberContext(aliases, identities, set(enabled))

    async def prepare(
        self,
        session,
        *,
        guild_id: int | None,
        user_id: int,
        prompt: str,
        context_text: str,
        include_memories: bool,
        members: MemberContext,
        now: datetime | None = None,
        timing_metrics: dict[str, int] | None = None,
        prefetched_embedding: tuple[EmbeddingResult | None, int],
    ) -> PreparedChatContext:
        metrics = timing_metrics
        memory = self.memory_service
        current_now = now or datetime.now(timezone.utc)
        settings = await _timed(metrics, "ctx_settings_ms", memory.get_prompt_settings(session, user_id))
        memory_relevant = include_memories and settings.memory_enabled
        if metrics is not None:
            metrics.update(ctx_tz_ms=0, ctx_mem_flag_ms=0, ctx_profile_ms=0)
        format_datetime = (
            format_current_datetime_context if should_include_datetime_for_prompt(prompt)
            else format_current_date_context
        )

        snapshots = watchlist = None
        if memory_relevant:
            watchlist = await _timed(metrics, "ctx_watchlist_ms", memory.get_active_market_watchlist(
                session, user_id=user_id, guild_id=guild_id, now=current_now, settings=settings,
            ))
        channel_aliases: list[Any] = []
        if guild_id is not None and should_include_channel_aliases_for_prompt(
            prompt=prompt, context_text=context_text,
        ):
            channel_aliases = await _timed(metrics, "ctx_chan_alias_ms", self.channel_alias_service.list_aliases(
                session, guild_id=guild_id,
            ))
        procedures: list[Any] = []
        if guild_id is not None and self.procedure_memory_service is not None:
            procedures = await _timed(metrics, "ctx_procedure_ms", self.procedure_memory_service.retrieve(
                session, guild_id=guild_id, query=prompt, limit=1,
            ))

        retrieval_started_at = time.perf_counter()
        embedding_result, embedding_ms = prefetched_embedding
        if metrics is not None:
            metrics.update(ctx_embed_ms=embedding_ms, ctx_embed_wait_ms=0)
        if embedding_result is not None:
            # The prefetch ran outside any session; account for it exactly once here.
            await _timed(metrics, "ctx_embed_usage_ms", memory.record_retrieval_query_embedding_usage(
                session, guild_id=guild_id, usage_user_id=user_id, embedding_result=embedding_result,
            ))

        memories: list[Memory] = []
        if memory_relevant:
            retriever_settings = getattr(getattr(memory, "retriever", None), "settings", None)
            plan = build_memory_retrieval_plan(
                prompt, maximum=getattr(retriever_settings, "memory_retrieval_limit", 6),
            )
            started = time.perf_counter()
            snapshots, memories = await memory.recall_for_prompt(
                session, user_id=user_id, guild_id=guild_id, query=prompt, now=current_now,
                query_embedding=embedding_result.embedding if embedding_result is not None else None,
                settings=settings,
                limit=plan.limit, include_history=plan.include_history,
                timings=metrics, related_user_ids=members.related_user_ids,
            )
            if metrics is not None:
                metrics["ctx_mem_query_ms"] = max(0, elapsed_ms(started) - metrics.setdefault("ctx_snapshot_ms", 0))
        retrieval_ms = elapsed_ms(retrieval_started_at) if memory_relevant else 0

        # Keep rank order within each block and group named members by first hit.
        general = memories
        related: dict[int, list[object]] = {}
        if members.related_user_ids:
            general = []
            for row in memories:
                if is_member_fact(row, members.related_user_ids):
                    related.setdefault(row.user_id, []).append(row)
                else:
                    general.append(row)

        format_started_at = time.perf_counter()
        prepared = PreparedChatContext(
            current_datetime_text=format_datetime(current_now, settings.timezone_name),
            memories_block=format_memories_block(general),
            personal_profile_block=format_personal_profile_block(
                settings.personal_profile_md if memory_relevant else ""
            ),
            channel_alias_block=format_channel_alias_block(channel_aliases),
            member_alias_block=format_member_reference_block(members.aliases, members.identities),
            mentioned_user_memories_block=format_related_memories_block(related),
            memory_snapshot_block=snapshots.rendered if snapshots is not None else "",
            memory_snapshot_source_count=snapshots.source_count if snapshots is not None else 0,
            market_watchlist_block=format_market_watchlist_block(watchlist),
            market_watchlist_symbols=tuple(getattr(watchlist, "symbols", ()) or ()),
            memory_enabled=settings.memory_enabled,
            retrieved_memories=memories,
            memory_retrieval_ms=retrieval_ms + embedding_ms,
            procedure_memory_block=format_procedure_matches(procedures),
            procedure_memory_ids=tuple(match.procedure_id for match in procedures),
        )
        if metrics is not None:
            metrics["ctx_prepare_format_ms"] = elapsed_ms(format_started_at)
        return prepared


async def _timed(metrics: dict[str, int] | None, key: str, awaitable: Awaitable[T]) -> T:
    started_at = time.perf_counter()
    result = await awaitable
    if metrics is not None:
        metrics[key] = elapsed_ms(started_at)
    return result


def _normalized_symbols(values: Iterable[object]) -> tuple[str, ...]:
    return watchlist_order(str(value).strip().upper() for value in values if str(value).strip())


def format_market_watchlist_block(watchlist: object | None) -> str:
    if watchlist is None:
        return "(none)"
    personal = _normalized_symbols(getattr(watchlist, "personal", ()))
    shared = _normalized_symbols(getattr(watchlist, "shared", ()))
    lines: list[str] = []
    if personal or shared:
        lines.append("Default quote basket: " + ", ".join(watchlist_order((*personal, *shared))))
    if personal:
        lines.append("Personal: " + ", ".join(personal))
    if shared:
        lines.append("Shared market-report defaults: " + ", ".join(shared))
    return "\n".join(lines) or "(none)"


def required_watchlist_symbols_for_request(request_text: str, symbols: Iterable[str]) -> tuple[str, ...]:
    if WATCHLIST_REPORT_RE.fullmatch(request_text.strip(" \t\r\n?!.")) is None:
        return ()
    return _normalized_symbols(symbols)


def _memory_line(memory: Any, member_id: int | None = None) -> str:
    tags = [str(getattr(memory, "memory_kind", None) or "fact")]
    status = getattr(memory, "status", None) or "active"
    if status != "active":
        tags.append(f"status={status}")
        end = getattr(memory, "valid_until", None)
        if member_id is None and end is not None:
            tags.append(f"ended={end.date().isoformat()}")
    predicate = str(getattr(memory, "predicate", "") or "").strip()
    if predicate:
        tags.append(f"key={predicate}")
    if member_id is None:
        entities = list(getattr(memory, "related_entities", None) or ())[:3]
        if entities:
            tags.append("entities=" + ",".join(entities))
    tags.append(str(memory.category))
    metadata = "; ".join(tags) + recall_labels(memory)
    if member_id is not None:
        return f"- user_id={member_id} [{metadata}] {memory.summary}"
    visibility = str(getattr(memory, "visibility", "private"))
    owner = "" if visibility == "private" else f"owner_user_id={memory.user_id}; "
    return f"- [{visibility}; {owner}{metadata}] {memory.summary}"


def format_memories_block(memories: Iterable[object]) -> str:
    return "\n".join(_memory_line(row) for row in memories) or "(none)"


def format_related_memories_block(related_memories: dict[int, list[object]]) -> str:
    return "\n".join(
        _memory_line(row, owner) for owner, rows in related_memories.items() for row in rows
    ) or "(none)"


def format_personal_profile_block(profile_md: str) -> str:
    return profile_md.strip() or "(none)"


def format_channel_alias_block(aliases: Iterable[object]) -> str:
    rendered = [f"- {getattr(alias, 'alias')}: channel_id={getattr(alias, 'channel_id')}" for alias in aliases]
    return "\n".join(rendered) if rendered else "(none configured)"


def select_related_memory_user_ids(
    *,
    current_user_id: int,
    mentioned_user_ids: Iterable[int],
    member_aliases: Iterable[MatchedMemberAlias],
    member_identities: Iterable[MatchedMemberIdentity] = (),
) -> list[int]:
    candidates = chain(
        map(int, mentioned_user_ids),
        (alias.user_id for alias in member_aliases),
        (identity.user_id for identity in member_identities),
    )
    selected: list[int] = []
    for owner in candidates:
        if owner != current_user_id and owner not in selected:
            selected.append(owner)
            if len(selected) == MAX_RELATED_MEMORY_USERS:
                break
    return selected


def should_include_channel_aliases_for_prompt(*, prompt: str, context_text: str) -> bool:
    return bool(CHANNEL_SEND_HINT_RE.search(f"{prompt}\n{context_text}"))


def should_include_datetime_for_prompt(prompt: str) -> bool:
    return bool(DATETIME_RELEVANCE_RE.search(prompt))


def should_retrieve_personal_memories_for_prompt(prompt: str) -> bool:
    return bool(MEMORY_RELEVANCE_RE.search(prompt))
