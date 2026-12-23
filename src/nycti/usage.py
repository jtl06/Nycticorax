"""Accounting writes, retention and a single report for commands, summaries and diagnostics."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
import logging
from typing import TYPE_CHECKING, Any, Callable

from sqlalchemy import case, delete, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import AgentRunEvent, AgentStepEvent, AppState, LiveBenchmarkAttemptRecord, MessageDebugEvent, ToolCallEvent, UsageEvent
from nycti.timing import ADDITIVE_TIMING_PARTS, CONTEXT_PROFILE_TIMING_PARTS, build_additive_timing_metrics

if TYPE_CHECKING:
    from nycti.llm.types import LLMUsage


def usage_event(*, usage: LLMUsage, guild_id: int | None, channel_id: int | None, user_id: int | None) -> UsageEvent:
    return UsageEvent(
        feature=usage.feature, provider=str(getattr(usage, "provider", "openai-default") or "openai-default")[:32],
        model=usage.model, guild_id=guild_id, channel_id=channel_id, user_id=user_id,
        prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens,
        total_tokens=usage.total_tokens, estimated_cost_usd=usage.estimated_cost_usd,
    )


def tool_event(
    *, tool_name: str, status: str, guild_id: int | None, channel_id: int | None, user_id: int | None, latency_ms: int,
) -> ToolCallEvent:
    return ToolCallEvent(tool_name=tool_name, status=str(status), guild_id=guild_id, channel_id=channel_id,
                         user_id=user_id, latency_ms=max(latency_ms, 0))


async def record_usage(
    session: AsyncSession, *, usage: LLMUsage, guild_id: int | None, channel_id: int | None, user_id: int | None,
) -> None:
    session.add(usage_event(usage=usage, guild_id=guild_id, channel_id=channel_id, user_id=user_id))
    await session.flush()


async def record_standalone_event(database: Any, build: Callable[..., UsageEvent | ToolCallEvent], **fields: object) -> None:
    """Best-effort write outside the batched agent telemetry path."""
    if not hasattr(database, "session"):
        return
    try:
        async with database.session() as session:
            session.add(build(**fields))
            await session.flush()
            await session.commit()
    except Exception:  # pragma: no cover - defensive telemetry path
        logging.getLogger(__name__).exception("Failed to record %s.", build.__name__)


async def record_message_debug_stats(
    session: AsyncSession, *, metrics: dict[str, int | str], guild_id: int | None, channel_id: int | None,
    user_id: int | None, source_message_id: int | None,
) -> None:
    parts = {**build_additive_timing_metrics(metrics),
             **{key: metrics[key] for key in CONTEXT_PROFILE_TIMING_PARTS if key in metrics}}
    events = [
        MessageDebugEvent(part=key, guild_id=guild_id, channel_id=channel_id, user_id=user_id,
                          source_message_id=source_message_id, latency_ms=max(value, 0))
        for key, value in parts.items() if key.endswith("_ms") and isinstance(value, int)
    ]
    if events:
        session.add_all(events)
        await session.flush()


async def _purge(session: AsyncSession, *statements: Any) -> int:
    deleted = 0
    for statement in statements:
        result = await session.execute(statement)
        deleted += int(getattr(result, "rowcount", 0) or 0)
    return deleted


async def prune_expired_live_benchmark_attempts(session: AsyncSession, *, now: datetime) -> int:
    return await _purge(session, delete(LiveBenchmarkAttemptRecord).where(LiveBenchmarkAttemptRecord.expires_at <= now))


async def prune_usage_events_before(session: AsyncSession, *, cutoff: datetime) -> int:
    return await _purge(session, delete(UsageEvent).where(UsageEvent.created_at < cutoff))


async def prune_message_debug_events_before(session: AsyncSession, *, cutoff: datetime) -> int:
    return await _purge(session, delete(MessageDebugEvent).where(MessageDebugEvent.created_at < cutoff))


async def prune_agent_telemetry_before(session: AsyncSession, *, cutoff: datetime) -> int:
    return await _purge(session, *(delete(model).where(model.created_at < cutoff)
                                   for model in (AgentStepEvent, ToolCallEvent, AgentRunEvent)))


async def prune_action_idempotency_before(session: AsyncSession, *, cutoff: datetime) -> int:
    return await _purge(session, delete(AppState).where(AppState.key.like("send_once:%"), AppState.updated_at < cutoff))


MAX_MODEL_ROWS = 5
MAX_CATEGORY_ROWS = 6
MAX_TOOL_ROWS = 6
MAX_DEBUG_TIMING_ROWS = 10
LOG_REPORT_LIMIT = 1900
CONTEXT_FEATURES = ("chat_reply", "chat_reply_final", "extended_context_summary", "vision_context")
TIMING_LABELS = {key: key.removeprefix("timing_").removesuffix("_ms") for key in ADDITIVE_TIMING_PARTS}
FEATURE_LABELS = {
    "chat_reply": "reply", "chat_tool_plan": "plan", "memory_extract": "mem_ext", "procedure_extract": "proc_ext",
    "chat_reply_synthesis": "synth", "chat_reply_final": "final", "chat_reply_continuation": "continue",
    "memory_retrieve_embed": "mem_emb", "extended_context_summary": "ctx_sum", "vision_context": "vision",
}
_TOOL_ALIASES = {  # report label -> current and legacy tool names
    "yt_transcript": ("yt_transcript", "youtube_transcript"),
    "url_extract": ("url_extract", "extract_url_content"),
    "channel_ctx": ("channel_ctx", "get_channel_context"),
    "send_msg": ("send_msg", "send_channel_message"),
    "profile_update": ("profile_update", "update_personal_profile"),
    "reminder": ("reminder", "create_reminder"),
    "quote": ("quote", "stock_quote"),
    "history": ("price_hist", "price_history"),
    "img_search": ("img_search", "image_search"),
    "web_search": ("web", "web_search"),
    "calc": ("calc", "python", "python_exec"),
    "feedback": ("report_issue",),
}
TOOL_LABELS = {name: label for label, names in _TOOL_ALIASES.items() for name in names}


@dataclass(slots=True)
class UsageRow:
    label: str
    event_count: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


@dataclass(slots=True)
class ToolRow:
    tool_name: str
    event_count: int
    ok_count: int
    error_count: int
    empty_count: int
    avg_latency_ms: int


@dataclass(slots=True)
class DebugTimingRow:
    part: str
    event_count: int
    avg_latency_ms: int
    max_latency_ms: int


@dataclass(slots=True)
class PromptCacheStats:
    calls: int
    hits: int
    read_tokens: int
    write_tokens: int
    savings_micro_usd: int
    hit_ms: int | None
    miss_ms: int | None


@dataclass(slots=True)
class UsageLogsSnapshot:
    usage_event_count: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    context_prompt_tokens: int
    context_completion_tokens: int
    context_total_tokens: int
    model_rows: list[UsageRow]
    category_rows: list[UsageRow]
    tool_rows: list[ToolRow]
    debug_timing_rows: list[DebugTimingRow]
    claude_cache: PromptCacheStats | None = None


_Section = tuple[str | None, tuple[str, ...], list[tuple[object, ...]]]


async def build_usage_logs_snapshot(session: AsyncSession, *, since: datetime, guild_id: int | None) -> UsageLogsSnapshot:
    Debug, Tool, Usage = MessageDebugEvent, ToolCallEvent, UsageEvent

    def total(expression: Any) -> Any:
        return func.coalesce(func.sum(expression), 0)

    async def grouped(model: Any, key: Any, *columns: Any, where: tuple[Any, ...] = (), order: Any, limit: int):
        scope = [model.created_at >= since, *([model.guild_id == guild_id] if guild_id is not None else []), *where]
        if key is None:
            return (await session.execute(select(*columns).where(*scope))).one()
        statement = select(key, *columns).where(*scope).group_by(key).order_by(desc(order)).limit(limit)
        return (await session.execute(statement)).all()

    tokens = (Usage.prompt_tokens, Usage.completion_tokens, Usage.total_tokens)
    usage_columns = (func.count(Usage.id), *map(total, tokens))
    in_context = Usage.feature.in_(CONTEXT_FEATURES)
    totals = await grouped(Usage, None, *usage_columns, *(total(case((in_context, col), else_=0)) for col in tokens),
                           order=None, limit=1)
    usage_rows = {
        key: [UsageRow(str(label), *(int(value) for value in values)) for label, *values in await grouped(
            Usage, getattr(Usage, key), *usage_columns, order=func.sum(Usage.total_tokens), limit=limit,
        )]
        for key, limit in (("model", MAX_MODEL_ROWS), ("feature", MAX_CATEGORY_ROWS))
    }
    tool_rows = await grouped(
        Tool, Tool.tool_name, func.count(Tool.id),
        *(total(case((Tool.status == status, 1), else_=0)) for status in ("ok", "error", "empty")),
        func.coalesce(func.avg(Tool.latency_ms), 0.0), order=func.count(Tool.id), limit=MAX_TOOL_ROWS,
    )
    timing_rows = await grouped(
        Debug, Debug.part, func.count(Debug.id), func.coalesce(func.avg(Debug.latency_ms), 0.0),
        func.coalesce(func.max(Debug.latency_ms), 0), where=(Debug.part.in_(ADDITIVE_TIMING_PARTS),),
        order=func.avg(Debug.latency_ms), limit=MAX_DEBUG_TIMING_ROWS,
    )
    # Only metered Claude turns have a signed savings value. Exclude legacy
    # rows, provider-attempt spans, other providers and pre-settlement failures.
    step = AgentStepEvent
    reads = step.details["cached_prompt_tokens"].as_integer()
    writes = step.details["cache_write_tokens"].as_integer()
    savings = step.details["cache_savings_micro_usd"].as_integer()
    calls, hits, read, written, net, warm, cold = await grouped(
        step, None, func.count(step.id), func.count().filter(reads > 0),
        total(reads), total(writes), total(savings),
        func.avg(step.latency_ms).filter(reads > 0), func.avg(step.latency_ms).filter(reads == 0),
        where=(step.provider == "anthropic", step.status == "ok", savings.is_not(None)), order=None, limit=1,
    )
    return UsageLogsSnapshot(
        usage_event_count=int(totals[0]), prompt_tokens=int(totals[1]), completion_tokens=int(totals[2]),
        total_tokens=int(totals[3]), context_prompt_tokens=int(totals[4]),
        context_completion_tokens=int(totals[5]), context_total_tokens=int(totals[6]),
        model_rows=usage_rows["model"], category_rows=usage_rows["feature"],
        tool_rows=[ToolRow(str(name), int(calls or 0), int(ok or 0), int(error or 0), int(empty or 0),
                           round(float(avg or 0.0)))
                   for name, calls, ok, error, empty, avg in tool_rows],
        debug_timing_rows=[DebugTimingRow(str(part), int(count or 0), round(float(avg or 0.0)), int(peak or 0))
                           for part, count, avg, peak in timing_rows],
        claude_cache=PromptCacheStats(calls, hits, read, written, net, round(warm) if warm is not None else None,
                                     round(cold) if cold is not None else None) if calls else None,
    )


def format_usage_logs_report(snapshot: UsageLogsSnapshot, *, window_label: str, now: datetime | None = None) -> str:
    s = snapshot
    context_share = round(s.context_total_tokens / s.total_tokens * 100.0, 1) if s.total_tokens > 0 else 0.0
    timing = {row.part: row for row in s.debug_timing_rows}
    total_avg = timing["timing_total_ms"].avg_latency_ms if "timing_total_ms" in timing else 0
    sections: list[_Section] = [
        ("timing_ms (avg phases add to total)", ("phase", "avg", "share", "n"), [
            (TIMING_LABELS.get(row.part, row.part.removesuffix("_ms")), row.avg_latency_ms,
             f"{row.avg_latency_ms / total_avg * 100:.1f}%" if total_avg > 0 else "0%", row.event_count)
            for row in (timing[part] for part in ADDITIVE_TIMING_PARTS if part in timing)
        ]),
        _usage_section("model", s.model_rows, _compact_model_name),
        _usage_section("feature", s.category_rows, lambda feature: FEATURE_LABELS.get(feature, feature)),
        (None, ("tool", "calls", "ok", "err", "empty", "avg_ms"), [
            (TOOL_LABELS.get(row.tool_name, row.tool_name), row.event_count, row.ok_count, row.error_count,
             row.empty_count, row.avg_latency_ms) for row in s.tool_rows
        ]),
    ]
    lines = [
        f"Usage logs for `{window_label}`", "```text",
        f"llm ev={s.usage_event_count:,} p={s.prompt_tokens:,} c={s.completion_tokens:,} t={s.total_tokens:,}",
        f"ctx t={s.context_total_tokens:,} ({context_share}%) "
        f"p={s.context_prompt_tokens:,} c={s.context_completion_tokens:,}",
    ]
    if cache := s.claude_cache:
        lines.append(f"Claude cache hits={cache.hits}/{cache.calls} read={cache.read_tokens:,} "
                     f"write={cache.write_tokens:,} net saved=${cache.savings_micro_usd / 1_000_000:.4f}")
        lines.append(f"model avg_ms hit={cache.hit_ms if cache.hit_ms is not None else '-'} "
                     f"miss={cache.miss_ms if cache.miss_ms is not None else '-'}")
    for title, headers, rows in sections:
        lines.extend([""] + ([title] if title else []))
        if not rows:
            lines.extend([" | ".join(headers), "(none)"])
            continue
        cells = [headers, *(tuple(text if len(text := str(value)) <= 30 else text[:30].rstrip() for value in row)
                            for row in rows)]
        widths = [max(len(row[index]) for row in cells) for index in range(len(headers))]
        lines.extend(" | ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip() for row in cells)
    rendered = "\n".join(lines + ["```"]).strip()
    return rendered if len(rendered) <= LOG_REPORT_LIMIT else rendered[: LOG_REPORT_LIMIT - 8].rstrip() + "\n...\n```"


def _usage_section(name: str, rows: list[UsageRow], label: Callable[[str], str]) -> _Section:
    cells: list[tuple[object, ...]] = [
        (label(row.label), row.event_count, f"{row.prompt_tokens:,}", f"{row.completion_tokens:,}", f"{row.total_tokens:,}")
        for row in rows
    ]
    return (None, (name, "ev", "p", "c", "t"), cells)


async def usage_logs_report(
    database: Any, *, since: datetime, guild_id: int | None, window_label: str, now: datetime | None = None,
) -> str:
    async with database.session() as session:
        snapshot = await build_usage_logs_snapshot(session, since=since, guild_id=guild_id)
    return format_usage_logs_report(snapshot, window_label=window_label, now=now)


def _compact_model_name(model: str) -> str:
    normalized = (model or "").strip()
    if not normalized:
        return "(unknown)"
    lowered = normalized.casefold()
    if not lowered.startswith("https://clarifai.com/"):
        return normalized
    marker = lowered.find("/models/")
    name = normalized[marker + len("/models/"):].split("/", 1)[0] if marker >= 0 else normalized.rsplit("/", 1)[-1]
    compact = re.sub(r"(?<=\d)_(?=\d)", ".", name.strip().casefold()).replace("_", "-")
    return f"clarif {compact}" if compact else "clarif"
