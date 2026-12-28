"""The single projection of a run's ordered events into live metrics, run summary, trace and diagnostics."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
from typing import TYPE_CHECKING, Any

from nycti.chat.orchestrator_support import first_result_line, increment_metric
from nycti.chat.contracts import AgentStep, AgentStepRecord, StopReason
from nycti.chat.tool_io import ToolOutcome, ToolStatus
from nycti.llm.payloads import parse_json_object_payload
from nycti.llm.responses_adapter import RESPONSES_OUTPUT_ITEMS_KEY

if TYPE_CHECKING:
    from nycti.llm.types import LLMUsage
    from nycti.market_reports import MarketReceipt

# Shared allowlist for persisted step rows and the diagnostic step payload.
STEP_FIELDS = (
    "step_index", "state", "feature", "requested_model", "active_model", "provider",
    "attempt", "tool_name", "argument_hash", "status", "stop_reason", "prompt_version",
    "latency_ms", "prompt_tokens", "completion_tokens", "total_tokens", "details",
)
_TRACE_TURN_NAMES = {"chat_reply_final": "chat_final", "chat_reply_continuation": "chat_continuation"}


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class RunRecord:
    """The writer gets counters and sanitized step metadata, never the conversation or tool payloads."""
    run_id: str
    final_status: str
    stop_reason: StopReason
    latency_ms: int
    model_turn_count: int
    tool_call_count: int
    correction_categories: tuple[str, ...]
    tool_cost_units: int
    deep_research_calls: int
    continuation_count: int
    failure_reason: str
    steps: tuple[AgentStepRecord, ...]
    usage: tuple[LLMUsage, ...]

    @property
    def correction_count(self) -> int:
        return len(self.correction_categories)

    def summary(self) -> dict[str, int | str]:
        return {key: getattr(self, key) for key in (
            "run_id", "final_status", "stop_reason", "latency_ms", "model_turn_count",
            "tool_call_count", "correction_count", "continuation_count",
        )}


def argument_field_names(tool_name: str, arguments: str) -> tuple[str, ...]:
    """Only schema keys are safe: an unrecognized JSON key can itself contain user data."""
    from nycti.chat.tools.registry import get_tool_spec

    spec = get_tool_spec(tool_name)
    if spec is None:
        return ()
    payload = parse_json_object_payload(arguments, strict=True)
    if payload is None:
        return ()
    return tuple(sorted(arg.name for arg in spec.inputs.arguments() if arg.name in payload)[:12])


def project_step(
    step: AgentStepRecord, metrics: dict[str, int | str], *, outcome: ToolOutcome | None, model_chars: int | None,
) -> None:
    """Fold one appended step event into the live per-request counters."""
    if step.feature.endswith("_provider_attempt"):
        increment_metric(metrics, "provider_attempt_count")
        for key in ("request_ms", "parse_ms"):
            increment_metric(metrics, "provider_" + key, step.details.get(key, 0))
        return
    if step.state == AgentStep.TOOLS:
        increment_metric(metrics, "tool_call_count")
        if outcome is not None:
            project_tool_metrics(metrics, outcome, model_chars)
        return
    if step.state not in (AgentStep.MODEL, AgentStep.FINALIZE):
        return
    increment_metric(metrics, "chat_llm_ms", step.latency_ms)
    if step.status != "ok":
        increment_metric(metrics, "chat_cancelled_turn_count" if step.status == "cancelled" else "chat_provider_failure_count")
        return
    reasoning = step.details.get("reasoning_tokens", 0)
    for key, count in (
        ("prompt", step.prompt_tokens), ("completion", step.completion_tokens), ("total", step.total_tokens),
        ("cached_prompt", step.details.get("cached_prompt_tokens", 0)), ("reasoning", reasoning),
        ("visible_output", max(step.completion_tokens - reasoning, 0)),
    ):
        increment_metric(metrics, f"chat_{key}_tokens", count)
    if "cache_savings_micro_usd" in step.details:
        for field in ("cache_write_tokens", "cache_savings_micro_usd"):
            increment_metric(metrics, f"chat_{field}", step.details[field])
    metrics["active_chat_model"] = step.active_model
    metrics["active_chat_provider"] = step.provider or "unknown"


def project_tool_metrics(metrics: dict[str, int | str], outcome: ToolOutcome, model_chars: int | None) -> None:
    # Keep content and receipts out of persisted step metadata.
    raw = len(outcome.model_content())
    if model_chars is None:
        model_chars = raw
    for key, amount in (("raw", raw), ("model", model_chars), ("saved", raw - model_chars)):
        increment_metric(metrics, f"tool_evidence_{key}_chars", amount)
    for key, value in outcome.result.metrics.items():
        if key == "personal_skill_ids" and key in metrics:
            metrics[key] = f"{metrics[key]},{value}"
        elif key == "stock_quote_success_symbol_count" and isinstance(value, int):
            metrics[key] = max(int(metrics.get(key, 0)), value)
        elif isinstance(value, int):
            increment_metric(metrics, key, value)
        else:
            metrics[key] = value


def project_completion(
    metrics: dict[str, int | str], record: RunRecord, messages: list[dict[str, object]],
    outcomes: list[ToolOutcome], reports: tuple[MarketReceipt, ...],
) -> None:
    """Project the same completion used by SQLite into the private replay and debug fields."""
    from nycti.market_receipts import RECEIPTS_KEY, serialize_receipts

    metrics.update(
        _diagnostic_agent_messages_json=diagnostic_json(messages),
        _diagnostic_tool_fixtures_json=tool_fixtures_json(outcomes),
        _diagnostic_agent_steps_json=steps_json(record.steps),
        **{f"agent_{key}": value for key, value in record.summary().items()},
        agent_tool_cost_units=record.tool_cost_units,
        agent_deep_research_call_count=record.deep_research_calls,
        agent_correction_categories=", ".join(record.correction_categories) or "(none)",
        agent_total_tokens=sum(max(int(getattr(usage, "total_tokens", 0)), 0) for usage in record.usage),
        agent_successful_tool_sequence=", ".join(o.call.name for o in outcomes if o.result.status == ToolStatus.OK) or "(none)",
    )
    if reports:
        metrics[RECEIPTS_KEY] = serialize_receipts(reports)
    if record.failure_reason:
        metrics["agent_final_failure_reason"] = record.failure_reason
    if rendered := render_trace(record.steps, outcomes):
        metrics["agent_trace"] = rendered


def render_trace(steps: Sequence[AgentStepRecord], results: Sequence[ToolOutcome]) -> str:
    lines = []
    outcomes = iter(results)
    for event in steps:
        if event.state == AgentStep.DONE or event.feature.endswith("_provider_attempt"):
            continue
        if event.tool_name:
            name = f"tool:{event.tool_name}"
            outcome = next(outcomes, None)
            attrs: dict[str, object] = dict(status=event.status, result=first_result_line(outcome.result.content) if outcome else "")
        elif event.status != "ok":
            name = "chat_failure"
            attrs = dict(feature=event.feature, error_kind=event.details.get("error_kind"))
        else:
            name = _TRACE_TURN_NAMES.get(event.feature, "chat_turn")
            attrs = dict(model=event.active_model, feature=event.feature, tokens=event.total_tokens,
                         tool_calls=event.details.get("tool_calls"))
        texts = ((key, str(value).strip() if value is not None else "") for key, value in attrs.items())
        values = [f"{key}=" + (text[:68].rstrip() + " [truncated]" if len(text) > 80 else text)
                  for key, text in texts if text]
        suffix = f" ({', '.join(values)})" if values else ""
        lines.append(f"{name}: {max(event.latency_ms, 0)}ms{suffix}")
    return "\n".join(lines)


def step_fields(record: AgentStepRecord) -> dict[str, object]:
    return {key: value for key in STEP_FIELDS if (value := getattr(record, key)) is not None and value != ""}


def steps_json(records: Sequence[AgentStepRecord]) -> str:
    return diagnostic_json([step_fields(record) for record in records])


def diagnostic_steps(serialized: object) -> list[dict[str, Any]]:
    """Decode saved step events for replays, diagnostics and procedural learning."""
    if isinstance(serialized, str):
        try:
            serialized = json.loads(serialized)
        except json.JSONDecodeError:
            return []
    return [row for row in serialized if isinstance(row, dict)] if isinstance(serialized, list) else []


def tool_fixtures_json(outcomes: list[ToolOutcome]) -> str:
    from nycti.llm.payloads import parse_json_object_payload

    return diagnostic_json([
        {
            "tool": outcome.call.name,
            "arguments": parse_json_object_payload(outcome.call.arguments, strict=True) or {},
            "content": outcome.result.content[:16_000],
            "status": str(outcome.result.status),
            "provenance": list(outcome.result.provenance),
        }
        for outcome in outcomes
    ])


def diagnostic_json(payload: object) -> str:
    return json.dumps(_sanitize(payload), ensure_ascii=True, sort_keys=True, default=str)


def _sanitize(value: object) -> object:
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, dict):
        if value.get("type") == "image_url":
            return {"type": "image_url", "image_url": "[image omitted]"}
        return {str(key): "[Responses continuation state omitted]" if key == RESPONSES_OUTPUT_ITEMS_KEY
                else _sanitize(item) for key, item in value.items()}
    if isinstance(value, str) and value.startswith("data:image/"):
        return "[embedded image omitted]"
    if isinstance(value, str) and len(value) > 40_000:
        return value[:39_984].rstrip() + "\n[truncated]"
    return value
