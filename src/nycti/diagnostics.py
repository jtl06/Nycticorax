"""Shared diagnostic reporting primitives and the admin `plsfix` telemetry bundle."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from typing import Any

PLSFIX_RE = re.compile(r"\bpls\s*fix\b|\bplsfix\b|\bplease\s+fix\b", re.IGNORECASE)
DIAGNOSTIC_BUNDLE_HOURS = 6
RECENT_ROW_LIMIT = 24
SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)([\"']?(?:api[_-]?key|access[_-]?token|auth[_-]?token|token|password|secret)"
    r"[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;}]+)"
)
BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+\-/=]+")


@dataclass(slots=True)
class DiagnosticRequest:
    guild_id: int | None
    channel_id: int
    user_id: int
    message_id: int
    message_url: str
    prompt: str


def is_plsfix_request(prompt: str) -> bool:
    return bool(PLSFIX_RE.search(prompt))


def redact_diagnostic_secrets(text: str) -> str:
    redacted = SECRET_ASSIGNMENT_RE.sub(r'\1"[redacted]"', text)
    return BEARER_RE.sub("Bearer [redacted]", redacted)


def one_line(value: str, limit: int) -> str:
    """Collapse whitespace, defuse code fences and cap length for Discord debug text."""
    cleaned = " ".join(value.replace("```", "'''").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


def text_block(*lines: str) -> str:
    return "```text\n" + "\n".join(lines) + "\n```"


def format_table(header: str, rows: Iterable[Sequence[object]]) -> list[str]:
    return [header, *(" | ".join(str(cell) for cell in row) for row in rows)]


def step_model(row: Any) -> str:
    return str(row.active_model or row.requested_model or "")


async def send_plsfix_diagnostics(
    bot,
    *,
    database,
    settings,
    request: DiagnosticRequest,
    now: datetime | None = None,
) -> bool:
    from nycti.error_debug import send_error_debug_message

    if settings.error_debug_channel_id is None:
        return False
    bundle = await build_plsfix_diagnostic_bundle(
        database, request=request, captured_at=now or datetime.now(timezone.utc)
    )
    return await send_error_debug_message(
        bot,
        channel_id=settings.error_debug_channel_id,
        content=text_block(
            "nycti_plsfix_bundle",
            f"source_channel_id: {request.channel_id}",
            f"source_message_id: {request.message_id}",
            f"source_user_id: {request.user_id}",
            f"source_message_url: {request.message_url}",
            f"window_hours: {DIAGNOSTIC_BUNDLE_HOURS}",
            "attachment: recent diagnostic bundle for Codex",
        ),
        attachment_text=bundle,
        attachment_filename=f"nycti-plsfix-{request.message_id}.txt",
    )


async def build_plsfix_diagnostic_bundle(
    database,
    *,
    request: DiagnosticRequest,
    captured_at: datetime,
    hours: int = DIAGNOSTIC_BUNDLE_HOURS,
) -> str:
    from sqlalchemy import desc, select

    from nycti.db.models import AgentStepEvent, MessageDebugEvent, ToolCallEvent
    from nycti.discord.logs import build_usage_logs_snapshot, format_usage_logs_report

    tables: tuple[tuple[str, Any, str, Callable[[Any], list[object]]], ...] = (
        (
            "recent_agent_steps", AgentStepEvent,
            "time | run | idx | state | feature | model | tool | status | stop | ms | tok",
            lambda row: [
                row.run_id[:8], row.step_index, row.state, row.feature or "",
                _compact_model(step_model(row)), row.tool_name or "", row.status or "",
                row.stop_reason or "", row.latency_ms, row.total_tokens,
            ],
        ),
        (
            "recent_tool_calls", ToolCallEvent, "time | tool | status | ms | channel | user",
            lambda row: [row.tool_name, row.status, row.latency_ms, row.channel_id or "", row.user_id or ""],
        ),
        (
            "recent_message_debug_timings", MessageDebugEvent,
            "time | part | ms | source_message | channel | user",
            lambda row: [
                row.part, row.latency_ms, row.source_message_id or "", row.channel_id or "", row.user_id or "",
            ],
        ),
    )
    since = captured_at - timedelta(hours=hours)
    sections: list[str] = []
    async with database.session() as session:
        usage_report = format_usage_logs_report(
            await build_usage_logs_snapshot(session, since=since, guild_id=request.guild_id),
            window_label=f"last {hours}h",
            now=captured_at,
        )
        for title, event, header, cells in tables:
            rows = (
                await session.scalars(
                    select(event)
                    .where(event.created_at >= since, event.guild_id == request.guild_id)
                    .order_by(desc(event.created_at))
                    .limit(RECENT_ROW_LIMIT)
                )
            ).all()
            table = format_table(header, ([_time(row.created_at), *cells(row)] for row in rows))
            sections += ["", title, *(table if rows else ["(none)"])]

    return "\n".join([
        "nycti_plsfix_diagnostic_bundle",
        f"captured_at: {captured_at.isoformat()}",
        f"window_start: {since.isoformat()}",
        f"guild_id: {request.guild_id}",
        f"source_channel_id: {request.channel_id}",
        f"source_message_id: {request.message_id}",
        f"source_user_id: {request.user_id}",
        f"source_message_url: {request.message_url}",
        f"prompt: {one_line(request.prompt, 500)}",
        "",
        "usage_summary",
        usage_report,
        *sections,
        "",
        "notes",
        "- This bundle is generated by @Nycti plsfix and contains DB-backed operational telemetry only.",
        "- It does not include raw Discord message history or secrets.",
    ])


def _time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%m-%d %H:%M:%S")


def _compact_model(model: str) -> str:
    if "/models/" in model:
        model = model.rsplit("/models/", 1)[-1]
    return model.rsplit("/", 1)[-1][:32]
