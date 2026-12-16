"""Declarative usage/timing/tool report over the accounting tables, shared by /logs and the daily summary."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from typing import Any

from sqlalchemy import case, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.discord.common import require_guild
from nycti.timing import ADDITIVE_TIMING_PARTS

import discord
from discord import app_commands

MAX_MODEL_ROWS = 5
MAX_CATEGORY_ROWS = 6
MAX_TOOL_ROWS = 6
MAX_DEBUG_TIMING_ROWS = 10
LOG_REPORT_LIMIT = 1900
CONTEXT_FEATURES = ("chat_reply", "chat_reply_final", "extended_context_summary", "vision_context")
TIMING_LABELS = {
    "timing_total_ms": "total", "timing_model_ms": "model", "timing_tools_ms": "tools",
    "timing_memory_ms": "memory", "timing_context_ms": "context", "timing_send_ms": "send",
    "timing_vision_ms": "vision", "timing_db_ms": "db", "timing_other_ms": "other",
    "youtube_transcript_ms": "yt_tr", "tool_planner_ms": "planner", "memory_retrieval_ms": "mem_get",
    "reply_send_ms": "send", "chat_synthesis_ms": "synth", "chat_rewrite_ms": "rewrite",
    "context_fetch_ms": "ctx_fetch", "vision_summary_ms": "vision", "web_search_ms": "web", "stock_quote_ms": "quote",
}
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


_Section = tuple[str | None, tuple[str, ...], list[tuple[object, ...]]]


async def build_usage_logs_snapshot(session: AsyncSession, *, since: datetime, guild_id: int | None) -> UsageLogsSnapshot:
    from nycti.db.models import MessageDebugEvent as Debug, ToolCallEvent as Tool, UsageEvent as Usage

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
        f"llm ev={_num(s.usage_event_count)} p={_num(s.prompt_tokens)} c={_num(s.completion_tokens)} t={_num(s.total_tokens)}",
        f"ctx t={_num(s.context_total_tokens)} ({context_share}%) "
        f"p={_num(s.context_prompt_tokens)} c={_num(s.context_completion_tokens)}",
    ]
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
        (label(row.label), row.event_count, _num(row.prompt_tokens), _num(row.completion_tokens), _num(row.total_tokens))
        for row in rows
    ]
    return (None, (name, "ev", "p", "c", "t"), cells)


async def usage_logs_report(
    database: Any, *, since: datetime, guild_id: int | None, window_label: str, now: datetime | None = None,
) -> str:
    async with database.session() as session:
        snapshot = await build_usage_logs_snapshot(session, since=since, guild_id=guild_id)
    return format_usage_logs_report(snapshot, window_label=window_label, now=now)


def _num(value: int) -> str:
    return f"{value:,}"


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


def _resolve_window(*, period: str, hours: int | None, now: datetime) -> tuple[datetime, str]:
    if period == "week":
        return now - timedelta(days=7), "last 7d"
    window_hours = (hours or 24) if period == "custom" else 24
    return now - timedelta(hours=window_hours), f"last {window_hours}h"


def register_logs_command(bot: Any, *, guild: Any = None) -> None:
    @bot.tree.command(name="logs", description="Show recent model/token/tool usage logs.", guild=guild)
    @app_commands.guild_only()
    @app_commands.describe(
        period="Window preset: day, week, or custom",
        hours="Used only when period is `custom` (1-720)",
    )
    @app_commands.choices(period=[app_commands.Choice(name=name, value=name) for name in ("day", "week", "custom")])
    async def logs_command(
        interaction: discord.Interaction,
        period: str = "day",
        hours: app_commands.Range[int, 1, 720] | None = None,
    ) -> None:
        guild = await require_guild(interaction, manage="view logs")
        if guild is None:
            return
        now = datetime.now(timezone.utc)
        since, window_label = _resolve_window(period=period, hours=hours, now=now)
        report = await usage_logs_report(bot.database, since=since, guild_id=guild.id,
                                         window_label=window_label, now=now)
        await interaction.response.send_message(report, ephemeral=True)
