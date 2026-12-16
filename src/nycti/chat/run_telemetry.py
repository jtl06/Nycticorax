"""Persist correlated run, step and usage rows off the reply path."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from nycti.agent_trace import RunRecord, step_fields
from nycti.background_worker import BoundedBackgroundWorker
from nycti.chat.tool_io import RequestScope

if TYPE_CHECKING:
    from nycti.db.session import Database

LOGGER = logging.getLogger(__name__)
TELEMETRY_QUEUE_MAXSIZE = 128
TELEMETRY_DRAIN_TIMEOUT_SECONDS = 5.0
_NONNEGATIVE_STEP_FIELDS = ("latency_ms", "prompt_tokens", "completion_tokens", "total_tokens")


_Job = tuple[RunRecord, dict[str, int | None]]


class AgentRunTelemetryWriter:
    def __init__(self, database: Database, *, queue_maxsize: int = TELEMETRY_QUEUE_MAXSIZE) -> None:
        self.database = database
        self._jobs = BoundedBackgroundWorker[_Job](
            handler=self._flush_pending, name="nycti-agent-telemetry-writer", maxsize=queue_maxsize,
            logger=LOGGER, drain_timeout_seconds=TELEMETRY_DRAIN_TIMEOUT_SECONDS,
            error_label="Agent telemetry write",
        )

    def submit(self, record: RunRecord, *, scope: RequestScope) -> bool:
        """Queue nonessential telemetry without extending reply latency; retain only the completed record and IDs."""
        if self._jobs.closed or not (record.steps or record.usage) or not hasattr(self.database, "session"):
            return False
        ids = dict(guild_id=scope.guild_id, channel_id=scope.channel_id, user_id=scope.user_id)
        if self._jobs.submit((record, ids)):
            return True
        LOGGER.warning("Agent telemetry queue is full; dropping run %s.", record.run_id)
        return False

    async def close(self) -> None:
        """Best-effort bounded drain for shutdown."""
        await self._jobs.close()

    async def _flush_pending(self, job: _Job) -> None:
        from nycti.db.models import AgentRunEvent, AgentStepEvent
        from nycti.usage import tool_event, usage_event

        record, ids = job
        async with self.database.session() as session:
            session.add(AgentRunEvent(**record.summary(), **ids, failure_reason=record.failure_reason[:255] or None))
            for step in record.steps:
                values = step_fields(step) | {key: max(getattr(step, key), 0) for key in _NONNEGATIVE_STEP_FIELDS}
                session.add(AgentStepEvent(run_id=record.run_id, **values, **ids))
                if step.tool_name:
                    session.add(tool_event(tool_name=step.tool_name, status=step.status or "ok",
                                           latency_ms=step.latency_ms, **ids))
            session.add_all(usage_event(usage=item, **ids) for item in record.usage)
            await session.commit()
