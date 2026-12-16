"""Accounting rows, request timing persistence and retention for every telemetry table."""
from __future__ import annotations

from datetime import datetime
import logging
from typing import Any, Callable

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import AgentRunEvent, AgentStepEvent, AppState, LiveBenchmarkAttemptRecord, MessageDebugEvent, ToolCallEvent, UsageEvent
from nycti.llm.types import LLMUsage
from nycti.timing import CONTEXT_PROFILE_TIMING_PARTS, build_additive_timing_metrics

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
