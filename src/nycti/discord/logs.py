from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from typing import Any

from sqlalchemy import case, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.discord.common import SERVER_ONLY_MESSAGE, can_manage_guild
from nycti.usage import ADDITIVE_TIMING_PARTS

try:
    import discord
    from discord import app_commands
except ModuleNotFoundError:  # pragma: no cover - test environments may not install discord.py
    discord = None  # type: ignore[assignment]
    app_commands = None  # type: ignore[assignment]

MAX_MODEL_ROWS = 5
MAX_CATEGORY_ROWS = 6
MAX_TOOL_ROWS = 6
MAX_DEBUG_TIMING_ROWS = 10
LOG_REPORT_LIMIT = 1900
CONTEXT_FEATURES = (
    "chat_reply",
    "chat_reply_final",
    "extended_context_summary",
    "vision_context",
)
TIMING_LABELS = {
    "timing_total_ms": "total",
    "timing_model_ms": "model",
    "timing_tools_ms": "tools",
    "timing_memory_ms": "memory",
    "timing_context_ms": "context",
    "timing_send_ms": "send",
    "timing_vision_ms": "vision",
    "timing_db_ms": "db",
    "timing_other_ms": "other",
    "youtube_transcript_ms": "yt_tr",
    "tool_planner_ms": "planner",
    "memory_retrieval_ms": "mem_get",
    "reply_send_ms": "send",
    "chat_synthesis_ms": "synth",
    "chat_rewrite_ms": "rewrite",
    "context_fetch_ms": "ctx_fetch",
    "vision_summary_ms": "vision",
    "web_search_ms": "web",
    "stock_quote_ms": "quote",
}
FEATURE_LABELS = {
    "chat_reply": "reply",
    "chat_tool_plan": "plan",
    "memory_extract": "mem_ext",
    "procedure_extract": "proc_ext",
    "chat_reply_synthesis": "synth",
    "chat_reply_final": "final",
    "chat_reply_continuation": "continue",
    "memory_retrieve_embed": "mem_emb",
    "extended_context_summary": "ctx_sum",
    "vision_context": "vision",
}
TOOL_LABELS = {
    "yt_transcript": "yt_transcript",
    "browser_extract": "browser_extract",
    "url_extract": "url_extract",
    "channel_ctx": "channel_ctx",
    "send_msg": "send_msg",
    "profile_update": "profile_update",
    "reminder": "reminder",
    "quote": "quote",
    "price_hist": "history",
    "img_search": "img_search",
    "web": "web_search",
    "calc": "calc",
    "python": "calc",
    "youtube_transcript": "yt_transcript",
    "browser_extract_content": "browser_extract",
    "extract_url_content": "url_extract",
    "get_channel_context": "channel_ctx",
    "send_channel_message": "send_msg",
    "update_personal_profile": "profile_update",
    "create_reminder": "reminder",
    "stock_quote": "quote",
    "price_history": "history",
    "image_search": "img_search",
    "web_search": "web_search",
    "python_exec": "calc",
    "report_issue": "feedback",
}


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


async def build_usage_logs_snapshot(
    session: AsyncSession,
    *,
    since: datetime,
    guild_id: int | None,
) -> UsageLogsSnapshot:
    from nycti.db.models import MessageDebugEvent, ToolCallEvent, UsageEvent

    def filters(event):
        clauses = [event.created_at >= since]
        if guild_id is not None:
            clauses.append(event.guild_id == guild_id)
        return clauses

    token_columns = (UsageEvent.prompt_tokens, UsageEvent.completion_tokens, UsageEvent.total_tokens)
    sums = [func.coalesce(func.sum(col), 0) for col in token_columns]
    context = UsageEvent.feature.in_(CONTEXT_FEATURES)
    context_sums = [func.coalesce(func.sum(case((context, col), else_=0)), 0) for col in token_columns]
    totals = (await session.execute(
        select(func.count(UsageEvent.id), *sums, *context_sums).where(*filters(UsageEvent))
    )).one()

    async def usage_rows(group, limit: int) -> list[UsageRow]:
        rows = await session.execute(
            select(group, func.count(UsageEvent.id), *sums)
            .where(*filters(UsageEvent)).group_by(group)
            .order_by(desc(func.sum(UsageEvent.total_tokens))).limit(limit)
        )
        return [UsageRow(str(label), count, int(prompt), int(completion), int(total))
                for label, count, prompt, completion, total in rows]

    tool_rows_raw = (
        await session.execute(
            select(
                ToolCallEvent.tool_name,
                func.count(ToolCallEvent.id),
                func.coalesce(func.sum(case((ToolCallEvent.status == "ok", 1), else_=0)), 0),
                func.coalesce(func.sum(case((ToolCallEvent.status == "error", 1), else_=0)), 0),
                func.coalesce(func.sum(case((ToolCallEvent.status == "empty", 1), else_=0)), 0),
                func.coalesce(func.avg(ToolCallEvent.latency_ms), 0.0),
            )
            .where(*filters(ToolCallEvent))
            .group_by(ToolCallEvent.tool_name)
            .order_by(desc(func.count(ToolCallEvent.id)))
            .limit(MAX_TOOL_ROWS)
        )
    ).all()

    debug_timing_rows_raw = (
        await session.execute(
            select(
                MessageDebugEvent.part,
                func.count(MessageDebugEvent.id),
                func.coalesce(func.avg(MessageDebugEvent.latency_ms), 0.0),
                func.coalesce(func.max(MessageDebugEvent.latency_ms), 0),
            )
            .where(
                *filters(MessageDebugEvent),
                MessageDebugEvent.part.in_(ADDITIVE_TIMING_PARTS),
            )
            .group_by(MessageDebugEvent.part)
            .order_by(desc(func.avg(MessageDebugEvent.latency_ms)))
            .limit(MAX_DEBUG_TIMING_ROWS)
        )
    ).all()

    return UsageLogsSnapshot(
        usage_event_count=totals[0],
        prompt_tokens=int(totals[1]),
        completion_tokens=int(totals[2]),
        total_tokens=int(totals[3]),
        context_prompt_tokens=int(totals[4]),
        context_completion_tokens=int(totals[5]),
        context_total_tokens=int(totals[6]),
        model_rows=await usage_rows(UsageEvent.model, MAX_MODEL_ROWS),
        category_rows=await usage_rows(UsageEvent.feature, MAX_CATEGORY_ROWS),
        tool_rows=[
            ToolRow(
                tool_name=str(tool_name),
                event_count=int(event_count or 0),
                ok_count=int(ok_count or 0),
                error_count=int(error_count or 0),
                empty_count=int(empty_count or 0),
                avg_latency_ms=round(float(avg_latency_ms or 0.0)),
            )
            for tool_name, event_count, ok_count, error_count, empty_count, avg_latency_ms in tool_rows_raw
        ],
        debug_timing_rows=[
            DebugTimingRow(
                part=str(part),
                event_count=int(event_count or 0),
                avg_latency_ms=round(float(avg_latency_ms or 0.0)),
                max_latency_ms=int(max_latency_ms or 0),
            )
            for part, event_count, avg_latency_ms, max_latency_ms in debug_timing_rows_raw
        ],
    )


def format_usage_logs_report(
    snapshot: UsageLogsSnapshot,
    *,
    window_label: str,
    now: datetime | None = None,
) -> str:
    context_share = (
        round((snapshot.context_total_tokens / snapshot.total_tokens) * 100.0, 1)
        if snapshot.total_tokens > 0
        else 0.0
    )
    lines: list[str] = [
        f"Usage logs for `{window_label}`",
        "```text",
        f"llm ev={_num(snapshot.usage_event_count)} p={_num(snapshot.prompt_tokens)} "
        f"c={_num(snapshot.completion_tokens)} t={_num(snapshot.total_tokens)}",
        f"ctx t={_num(snapshot.context_total_tokens)} ({context_share}%) "
        f"p={_num(snapshot.context_prompt_tokens)} c={_num(snapshot.context_completion_tokens)}",
    ]
    timing_by_part = {row.part: row for row in snapshot.debug_timing_rows}
    total_timing = timing_by_part.get("timing_total_ms")
    total_avg = total_timing.avg_latency_ms if total_timing is not None else 0
    lines.extend(
        _format_section(
            "timing_ms (avg phases add to total)",
            ("phase", "avg", "share", "n"),
            [
                (
                    _compact_timing_name(part),
                    timing_by_part[part].avg_latency_ms,
                    _timing_share(timing_by_part[part].avg_latency_ms, total_avg),
                    timing_by_part[part].event_count,
                )
                for part in ADDITIVE_TIMING_PARTS
                if part in timing_by_part
            ],
        )
    )
    for name, rows, compact in (
        ("model", snapshot.model_rows, _compact_model_name),
        ("feature", snapshot.category_rows, _compact_feature_name),
    ):
        lines.extend(_format_section(
            None, (name, "ev", "p", "c", "t"),
            [(compact(row.label), row.event_count, _num(row.prompt_tokens),
              _num(row.completion_tokens), _num(row.total_tokens)) for row in rows],
        ))
    lines.extend(
        _format_section(
            None,
            ("tool", "calls", "ok", "err", "empty", "avg_ms"),
            [
                (
                    _compact_tool_name(row.tool_name),
                    row.event_count,
                    row.ok_count,
                    row.error_count,
                    row.empty_count,
                    row.avg_latency_ms,
                )
                for row in snapshot.tool_rows
            ],
        )
    )
    lines.append("```")

    rendered = "\n".join(lines).strip()
    if len(rendered) <= LOG_REPORT_LIMIT:
        return rendered
    return rendered[: LOG_REPORT_LIMIT - 8].rstrip() + "\n...\n```"


def _format_section(
    title: str | None,
    headers: tuple[str, ...],
    rows: list[tuple[object, ...]],
) -> list[str]:
    lines = [""]
    if title:
        lines.append(title)
    if not rows:
        lines.append(" | ".join(headers))
        lines.append("(none)")
        return lines
    rendered_rows = [tuple(_format_cell(value) for value in row) for row in rows]
    widths = [
        max(len(header), *(len(row[index]) for row in rendered_rows))
        for index, header in enumerate(headers)
    ]
    lines.append(_format_aligned_row(headers, widths))
    for row in rendered_rows:
        lines.append(_format_aligned_row(row, widths))
    return lines


def _format_cell(value: object, limit: int = 30) -> str:
    text = str(value)
    if len(text) > limit:
        return text[:limit].rstrip()
    return text


def _format_aligned_row(values: tuple[str, ...], widths: list[int]) -> str:
    return " | ".join(value.ljust(width) for value, width in zip(values, widths)).rstrip()


def _num(value: int) -> str:
    return f"{value:,}"


def _compact_timing_name(part: str) -> str:
    return TIMING_LABELS.get(part, part.removesuffix("_ms"))


def _timing_share(value: int, total: int) -> str:
    if total <= 0:
        return "0%"
    return f"{(value / total) * 100:.1f}%"


def _compact_feature_name(feature: str) -> str:
    return FEATURE_LABELS.get(feature, feature)


def _compact_tool_name(tool_name: str) -> str:
    return TOOL_LABELS.get(tool_name, tool_name)


def register_logs_command(bot: Any, *, guild: Any = None) -> None:
    @bot.tree.command(name="logs", description="Show recent model/token/tool usage logs.", guild=guild)
    @app_commands.guild_only()
    @app_commands.describe(
        period="Window preset: day, week, or custom",
        hours="Used only when period is `custom` (1-720)",
    )
    @app_commands.choices(
        period=[
            app_commands.Choice(name="day", value="day"),
            app_commands.Choice(name="week", value="week"),
            app_commands.Choice(name="custom", value="custom"),
        ],
    )
    async def logs_command(
        interaction: discord.Interaction,
        period: str = "day",
        hours: app_commands.Range[int, 1, 720] | None = None,
    ) -> None:
        if interaction.guild is None or interaction.user is None:
            await interaction.response.send_message(SERVER_ONLY_MESSAGE, ephemeral=True)
            return
        if not can_manage_guild(interaction.user):
            await interaction.response.send_message(
                "You need `Manage Server` permission to view logs.",
                ephemeral=True,
            )
            return

        now = datetime.now(timezone.utc)
        since, window_label = _resolve_window(
            period=period,
            hours=hours,
            now=now,
        )

        async with bot.database.session() as session:
            snapshot = await build_usage_logs_snapshot(
                session,
                since=since,
                guild_id=interaction.guild.id,
            )

        report = format_usage_logs_report(
            snapshot,
            window_label=window_label,
            now=now,
        )
        await interaction.response.send_message(report, ephemeral=True)


def _compact_model_name(model: str) -> str:
    normalized = (model or "").strip()
    if not normalized:
        return "(unknown)"
    lower_value = normalized.casefold()
    prefix = "https://clarifai.com/"
    if lower_value.startswith(prefix):
        marker = "/models/"
        marker_index = lower_value.find(marker)
        if marker_index >= 0:
            start = marker_index + len(marker)
            tail = normalized[start:]
            model_name = tail.split("/", 1)[0]
        else:
            model_name = normalized.rsplit("/", 1)[-1]
        compact = model_name.strip().casefold()
        compact = re.sub(r"(?<=\d)_(?=\d)", ".", compact)
        compact = compact.replace("_", "-")
        return f"clarif {compact}" if compact else "clarif"
    return normalized


def _resolve_window(
    *,
    period: str,
    hours: int | None,
    now: datetime,
) -> tuple[datetime, str]:
    if period == "week":
        return now - timedelta(days=7), "last 7d"
    if period == "custom":
        custom_hours = hours or 24
        return now - timedelta(hours=custom_hours), f"last {custom_hours}h"
    return now - timedelta(hours=24), "last 24h"
