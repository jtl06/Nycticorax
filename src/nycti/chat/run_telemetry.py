"""Persist correlated run, step and usage rows off the reply path."""
from __future__ import annotations

from functools import partial
import logging
from typing import TYPE_CHECKING, Callable

from nycti.agent_trace import step_fields
from nycti.background_worker import BoundedBackgroundWorker
from nycti.chat.contracts import AgentStepRecord
from nycti.chat.tool_io import RequestScope

if TYPE_CHECKING:
    from nycti.chat.run_state import AgentRun
    from nycti.db.session import Database
    from nycti.llm.types import LLMUsage

LOGGER = logging.getLogger(__name__)
TELEMETRY_QUEUE_MAXSIZE = 128
TELEMETRY_DRAIN_TIMEOUT_SECONDS = 5.0
_NONNEGATIVE_STEP_FIELDS = ("latency_ms", "prompt_tokens", "completion_tokens", "total_tokens")


def _telemetry_rows(
    summary: dict[str, object], steps: tuple[AgentStepRecord, ...], usage: tuple[LLMUsage, ...],
    scope: dict[str, int | None],
) -> list[object]:
    from nycti.db.models import AgentRunEvent, AgentStepEvent
    from nycti.usage import tool_event, usage_event

    rows: list[object] = [AgentRunEvent(**summary, **scope)]
    for step in steps:
        values = step_fields(step) | {key: max(getattr(step, key), 0) for key in _NONNEGATIVE_STEP_FIELDS}
        rows.append(AgentStepEvent(run_id=summary["run_id"], **values, **scope))
        if step.tool_name:
            rows.append(tool_event(tool_name=step.tool_name, status=step.status or "ok",
                                   latency_ms=step.latency_ms, **scope))
    return rows + [usage_event(usage=item, **scope) for item in usage]


class AgentRunTelemetryWriter:
    def __init__(self, database: Database, *, queue_maxsize: int = TELEMETRY_QUEUE_MAXSIZE) -> None:
        self.database = database
        self._jobs = BoundedBackgroundWorker[Callable[[], list[object]]](
            handler=self._flush_pending, name="nycti-agent-telemetry-writer", maxsize=queue_maxsize,
            logger=LOGGER, drain_timeout_seconds=TELEMETRY_DRAIN_TIMEOUT_SECONDS,
            error_label="Agent telemetry write",
        )

    def submit(self, run: AgentRun, *, scope: RequestScope) -> bool:
        """Queue nonessential telemetry without extending reply latency; snapshot the run now."""
        if self._jobs.closed or not (run.step_records or run.usage_records) or not hasattr(self.database, "session"):
            return False
        summary: dict[str, object] = {**run.summary(), "failure_reason": run.final_failure_reason[:255] or None}
        ids = dict(guild_id=scope.guild_id, channel_id=scope.channel_id, user_id=scope.user_id)
        if self._jobs.submit(partial(_telemetry_rows, summary, tuple(run.step_records), tuple(run.usage_records), ids)):
            return True
        LOGGER.warning("Agent telemetry queue is full; dropping run %s.", run.run_id)
        return False

    async def close(self) -> None:
        """Best-effort bounded drain for shutdown."""
        await self._jobs.close()

    async def _flush_pending(self, build_rows: Callable[[], list[object]]) -> None:
        async with self.database.session() as session:
            session.add_all(build_rows())
            await session.commit()
