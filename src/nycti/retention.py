"""Retention policy and the single-transaction maintenance pass that enforces it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Any

from sqlalchemy import delete

from nycti.db.models import MarketWatch

from nycti.feedback_store import prune_expired_response_diagnostics
from nycti.memory.maintenance import scrub_sensitive_memory
from nycti.procedures.service import ProcedureMemoryService
from nycti.usage import (
    prune_action_idempotency_before,
    prune_agent_telemetry_before,
    prune_expired_live_benchmark_attempts,
    prune_message_debug_events_before,
    prune_usage_events_before,
)

LOGGER = logging.getLogger(__name__)
USAGE_EVENTS_RETENTION_DAYS = 7
DELIVERED_REMINDER_RETENTION_DAYS = 30
MEMORY_RETENTION_NEVER_RETRIEVED_DAYS = 180
MEMORY_RETENTION_STALE_RETRIEVED_DAYS = 365


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    usage_days: int = USAGE_EVENTS_RETENTION_DAYS
    delivered_reminder_days: int = DELIVERED_REMINDER_RETENTION_DAYS
    memory_never_retrieved_days: int = MEMORY_RETENTION_NEVER_RETRIEVED_DAYS
    memory_stale_retrieved_days: int = MEMORY_RETENTION_STALE_RETRIEVED_DAYS

    @classmethod
    def from_settings(cls, settings: Any) -> RetentionPolicy:
        return cls(
            memory_never_retrieved_days=getattr(
                settings, "memory_retention_never_retrieved_days", MEMORY_RETENTION_NEVER_RETRIEVED_DAYS
            ),
            memory_stale_retrieved_days=getattr(
                settings, "memory_retention_stale_retrieved_days", MEMORY_RETENTION_STALE_RETRIEVED_DAYS
            ),
        )


async def run_retention_maintenance(database: Any, *, services: Any, policy: RetentionPolicy, now: datetime) -> None:
    """Only log committed work. Any failure rolls back the whole pass."""
    cutoff = now - timedelta(days=policy.usage_days)
    async with database.session() as session:
        await session.execute(delete(MarketWatch).where(
            MarketWatch.kind != "prediction", MarketWatch.status != "open", MarketWatch.resolved_at < cutoff,
        ))
        counts = {
            "usage": await prune_usage_events_before(session, cutoff=cutoff),
            "debug": await prune_message_debug_events_before(session, cutoff=cutoff),
            "telemetry": await prune_agent_telemetry_before(session, cutoff=cutoff),
            "action_keys": await prune_action_idempotency_before(session, cutoff=cutoff),
            "diagnostics": await prune_expired_response_diagnostics(session, now=now),
            "benchmarks": await prune_expired_live_benchmark_attempts(session, now=now),
            "reminders": await services.reminders.prune_delivered_before(
                session, cutoff=now - timedelta(days=policy.delivered_reminder_days),
            ),
            **await scrub_sensitive_memory(session, now),
            "stale_memories": await services.memory.prune_stale_memories(
                session, now=now,
                never_retrieved_older_than_days=policy.memory_never_retrieved_days,
                stale_retrieved_older_than_days=policy.memory_stale_retrieved_days,
            ),
        }
        if services.procedures is not None:
            counts["procedures"] = await services.procedures.prune(session, now=now)
        else:
            counts["procedures"] = await ProcedureMemoryService.prune_inactive(session, now=now, personal_only=True)
        # Expiry transitions are writes too, even when no row was deleted.
        await session.commit()
        changed = {name: count for name, count in counts.items() if count}
        if changed:
            LOGGER.info("Retention changes: %s", changed)
