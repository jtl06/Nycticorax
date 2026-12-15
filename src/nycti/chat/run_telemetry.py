from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from typing import TYPE_CHECKING

from nycti.chat.run_state import AgentReply, AgentStepRecord
from nycti.background_worker import BoundedBackgroundWorker
from nycti.llm.responses_adapter import RESPONSES_OUTPUT_ITEMS_KEY

if TYPE_CHECKING:
    from nycti.llm.types import LLMUsage
    from nycti.chat.run_state import AgentRun, ToolOutcome
    from nycti.db.session import Database

LOGGER = logging.getLogger(__name__)
TELEMETRY_QUEUE_MAXSIZE = 128
TELEMETRY_DRAIN_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class _PendingTelemetry:
    summary: dict[str, object]
    steps: tuple[AgentStepRecord, ...]
    usage: tuple[LLMUsage, ...]
    scope: dict[str, int | None]


# Shared allowlist for persistent events and the diagnostic trace.
_STEP_FIELDS = (
    "step_index", "state", "feature", "requested_model", "active_model", "provider",
    "attempt", "tool_name", "argument_hash", "status", "stop_reason", "prompt_version",
    "latency_ms", "prompt_tokens", "completion_tokens", "total_tokens", "details",
)


def _step_fields(record: AgentStepRecord) -> dict[str, object]:
    return {key: value for key in _STEP_FIELDS
            if (value := getattr(record, key)) is not None and value != ""}


class AgentRunTelemetryWriter:
    def __init__(self, database: Database, *, queue_maxsize: int = TELEMETRY_QUEUE_MAXSIZE) -> None:
        self.database = database
        self._jobs = BoundedBackgroundWorker[_PendingTelemetry](
            handler=self._flush_pending,
            name="nycti-agent-telemetry-writer",
            maxsize=queue_maxsize,
            logger=LOGGER,
            drain_timeout_seconds=TELEMETRY_DRAIN_TIMEOUT_SECONDS,
            error_label="Agent telemetry write",
        )

    def submit(
        self,
        run: AgentRun,
        *,
        guild_id: int | None,
        channel_id: int | None,
        user_id: int,
    ) -> bool:
        """Queue nonessential telemetry without extending reply latency."""
        if (
            self._jobs.closed
            or not (run.step_records or run.usage_records)
            or not hasattr(self.database, "session")
        ):
            return False
        summary = dict(
            run_id=run.run_id, final_status=run.final_status, stop_reason=run.stop_reason,
            failure_reason=run.final_failure_reason[:255] or None, latency_ms=run.elapsed_ms(),
            model_turn_count=run.model_turns, tool_call_count=run.tool_calls,
            correction_count=run.corrections, continuation_count=run.continuations,
        )
        scope = dict(guild_id=guild_id, channel_id=channel_id, user_id=user_id)
        pending = _PendingTelemetry(summary, tuple(run.step_records), tuple(run.usage_records), scope)
        if not self._jobs.submit(pending):
            LOGGER.warning("Agent telemetry queue is full; dropping run %s.", run.run_id)
            return False
        return True

    async def close(self) -> None:
        """Best-effort bounded drain for shutdown."""
        await self._jobs.close()

    async def _flush_pending(self, pending: _PendingTelemetry) -> None:
        from nycti.db.models import AgentRunEvent, AgentStepEvent
        from nycti.usage import tool_event, usage_event

        scope = pending.scope
        rows = [AgentRunEvent(**pending.summary, **scope)]
        for step in pending.steps:
            values = _step_fields(step)
            for key in ("latency_ms", "prompt_tokens", "completion_tokens", "total_tokens"):
                values[key] = max(getattr(step, key), 0)
            rows.append(AgentStepEvent(run_id=pending.summary["run_id"], **values, **scope))
            if step.tool_name:
                rows.append(tool_event(tool_name=step.tool_name, status=step.status or "ok",
                                       latency_ms=step.latency_ms, **scope))
        rows.extend(usage_event(usage=usage, **scope) for usage in pending.usage)
        async with self.database.session() as session:
            session.add_all(rows)
            await session.commit()


async def complete_agent_run(
    *,
    writer: AgentRunTelemetryWriter | None,
    run: AgentRun,
    text: str,
    reasoning: list[str],
    guild_id: int | None,
    channel_id: int | None,
    user_id: int,
) -> tuple[AgentReply, list[str]]:
    from nycti.agent_trace import render_trace
    from nycti.chat.run_state import AgentStep, StopReason, ToolStatus
    from nycti.chat.routing_evaluation import record_runtime_routing_metrics

    metrics = run.metrics
    if metrics is not None:
        metrics["_diagnostic_agent_messages_json"] = _serialize_diagnostic_messages(
            run.messages
        )
        metrics["_diagnostic_tool_fixtures_json"] = _serialize_tool_fixtures(
            run.outcomes
        )
    run.step = AgentStep.DONE
    if metrics is not None:
        metrics["agent_model_turn_count"] = run.model_turns
        metrics["agent_tool_call_count"] = run.tool_calls
        metrics["agent_tool_cost_units"] = run.tool_cost_units
        metrics["agent_deep_research_call_count"] = run.deep_research_calls
        metrics["agent_correction_count"] = run.corrections
        metrics["agent_correction_categories"] = (
            ", ".join(sorted(str(kind) for kind in run.correction_kinds)) or "(none)"
        )
        metrics["agent_continuation_count"] = run.continuations
        metrics["agent_total_tokens"] = sum(
            max(int(getattr(usage, "total_tokens", 0)), 0)
            for usage in run.usage_records
        )
        metrics["agent_stop_reason"] = str(run.stop_reason or StopReason.FINAL_TEXT)
        metrics["agent_final_status"] = run.final_status
        metrics["agent_successful_tool_sequence"] = ", ".join(
            outcome.tool_name
            for outcome in run.outcomes
            if outcome.status == ToolStatus.OK
        ) or "(none)"
        if run.final_failure_reason:
            metrics["agent_final_failure_reason"] = run.final_failure_reason
        if rendered := render_trace(run):
            metrics["agent_trace"] = rendered
    routing_metrics = metrics if metrics is not None else {}
    record_runtime_routing_metrics(routing_metrics, run=run, answer_text=text)
    plan = run.answer_plan
    run.add_step_record(
        state=AgentStep.DONE,
        status="stopped",
        stop_reason=str(run.stop_reason or StopReason.FINAL_TEXT),
        details={
            "correction_categories": sorted(str(kind) for kind in run.correction_kinds),
            "tool_budget": {
                "cost_units": run.tool_cost_units,
                "deep_research_calls": run.deep_research_calls,
            },
            "routing": {
                "exposed_tools": sorted(plan.eligible_tool_names) if plan is not None else [],
                "promoted_tools": list(plan.promoted_tool_names) if plan is not None else [],
                "unavailable_promoted_tools": (
                    list(plan.unavailable_promoted_tool_names) if plan is not None else []
                ),
                "called_tools": sorted(run.attempted_tools),
                "successful_tools": sorted(run.successful_tools),
                "exposure_miss_count": routing_metrics.get("routing_exposure_miss_count", 0),
                "tool_call_miss_count": routing_metrics.get("routing_tool_call_miss_count", 0),
                "grounding_expected": routing_metrics.get("routing_grounding_expected", 0),
                "grounding_miss_count": routing_metrics.get("routing_grounding_miss_count", 0),
                "latency_ms": run.elapsed_ms(),
                "grounding_quality_score": (
                    routing_metrics.get("routing_grounding_quality_score", "unscored")
                ),
            },
        },
    )
    if metrics is not None:
        metrics["_diagnostic_agent_steps_json"] = _serialize_diagnostic_steps(
            run.step_records
        )
    if writer is not None:
        queued = writer.submit(run, guild_id=guild_id, channel_id=channel_id, user_id=user_id)
        if metrics is not None:
            metrics["agent_telemetry_queued"] = int(queued)
    reply = AgentReply(
        text=text, metrics=metrics, status=run.final_status,
        stop_reason=run.stop_reason or StopReason.FINAL_TEXT,
        usage=tuple(run.usage_records), steps=tuple(run.step_records),
        sources=run.evidence.public_sources,
        correction_context=any(
            outcome.tool_name == "report_issue" and outcome.metrics.get("response_issue_log_count") == 1
            for outcome in run.outcomes
        ),
    )
    return reply, reasoning


def _serialize_diagnostic_messages(messages: list[dict[str, object]]) -> str:
    return _diagnostic_json(messages)


def _diagnostic_json(payload: object) -> str:
    return json.dumps(
        _sanitize_diagnostic_value(payload),
        ensure_ascii=True,
        indent=2,
        sort_keys=True,
        default=str,
    )


def _serialize_tool_fixtures(outcomes: list[ToolOutcome]) -> str:
    payload: list[dict[str, object]] = []
    for outcome in outcomes:
        try:
            parsed_arguments = json.loads(outcome.arguments)
        except (json.JSONDecodeError, TypeError):
            parsed_arguments = {}
        payload.append(
            {
                "tool": outcome.tool_name,
                "arguments": parsed_arguments if isinstance(parsed_arguments, dict) else {},
                "content": outcome.content[:16_000],
                "status": str(outcome.status),
                "provenance": list(outcome.provenance),
            }
        )
    return _diagnostic_json(payload)


def _serialize_diagnostic_steps(records: list[AgentStepRecord]) -> str:
    return _diagnostic_json([_step_fields(record) for record in records])


def _sanitize_diagnostic_value(value: object) -> object:
    if isinstance(value, list):
        return [_sanitize_diagnostic_value(item) for item in value]
    if isinstance(value, dict):
        if value.get("type") == "image_url":
            return {"type": "image_url", "image_url": "[image omitted]"}
        return {
            str(key): (
                "[Responses continuation state omitted]"
                if key == RESPONSES_OUTPUT_ITEMS_KEY
                else _sanitize_diagnostic_value(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, str):
        if value.startswith("data:image/"):
            return "[embedded image omitted]"
        if len(value) > 40_000:
            return value[:39_984].rstrip() + "\n[truncated]"
    return value
