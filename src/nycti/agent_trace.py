"""The single projection of a run's ordered events into live metrics, run summary, trace and diagnostics."""
from __future__ import annotations

import json
from typing import Any

from nycti.market_receipts import RECEIPT_KEY, merge_report_receipt
from nycti.chat.orchestrator_support import first_result_line, increment_metric
from nycti.chat.run_state import AgentRun, AgentStep, AgentStepRecord, StopReason, ToolOutcome, ToolStatus
from nycti.llm.responses_adapter import RESPONSES_OUTPUT_ITEMS_KEY

# Shared allowlist for persisted step rows and the diagnostic step payload.
STEP_FIELDS = (
    "step_index", "state", "feature", "requested_model", "active_model", "provider",
    "attempt", "tool_name", "argument_hash", "status", "stop_reason", "prompt_version",
    "latency_ms", "prompt_tokens", "completion_tokens", "total_tokens", "details",
)
_TRACE_TURN_NAMES = {"chat_reply_final": "chat_final", "chat_reply_continuation": "chat_continuation"}
_ROUTING_COUNTS = ("exposure_miss_count", "tool_call_miss_count", "grounding_expected", "grounding_miss_count")


def project_step(step: AgentStepRecord, metrics: dict[str, int | str]) -> None:
    """Fold one appended step event into the live per-request counters."""
    if step.feature.endswith("_provider_attempt"):
        increment_metric(metrics, "provider_attempt_count")
        for key in ("request_ms", "parse_ms"):
            increment_metric(metrics, "provider_" + key, step.details.get(key, 0))
        return
    if step.state == AgentStep.TOOLS:
        increment_metric(metrics, "tool_call_count")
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
    metrics["active_chat_model"] = step.active_model
    metrics["active_chat_provider"] = step.provider or "unknown"


def project_tool_metrics(metrics: dict[str, int | str], outcome: ToolOutcome, model_chars: int) -> None:
    # Keep content and receipts out of persisted step metadata.
    raw = len(outcome.model_content())
    for key, amount in (("raw", raw), ("model", model_chars), ("saved", raw - model_chars)):
        increment_metric(metrics, f"tool_evidence_{key}_chars", amount)
    for key, value in outcome.metrics.items():
        if key == RECEIPT_KEY:
            merge_report_receipt(metrics, str(value))
        elif key == "stock_quote_success_symbol_count" and isinstance(value, int):
            metrics[key] = max(int(metrics.get(key, 0)), value)
        elif isinstance(value, int):
            increment_metric(metrics, key, value)
        else:
            metrics[key] = value


def project_completion(run: AgentRun, answer_text: str) -> dict[str, object]:
    """Fold the finished run into summary/routing metrics and return the DONE step details."""
    from nycti.chat.routing_evaluation import record_runtime_routing_metrics

    metrics = run.metrics
    stop_reason = str(run.stop_reason or StopReason.FINAL_TEXT)
    categories = sorted(str(kind) for kind in run.correction_kinds)
    if metrics is not None:
        metrics.update(
            _diagnostic_agent_messages_json=diagnostic_json(run.messages),
            _diagnostic_tool_fixtures_json=tool_fixtures_json(run.outcomes),
            agent_model_turn_count=run.model_turns, agent_tool_call_count=run.tool_calls,
            agent_tool_cost_units=run.tool_cost_units, agent_deep_research_call_count=run.deep_research_calls,
            agent_correction_count=run.corrections, agent_correction_categories=", ".join(categories) or "(none)",
            agent_continuation_count=run.continuations,
            agent_total_tokens=sum(max(int(getattr(usage, "total_tokens", 0)), 0) for usage in run.usage_records),
            agent_stop_reason=stop_reason, agent_final_status=run.final_status,
            agent_successful_tool_sequence=", ".join(
                outcome.tool_name for outcome in run.outcomes if outcome.status == ToolStatus.OK
            ) or "(none)",
        )
        if run.final_failure_reason:
            metrics["agent_final_failure_reason"] = run.final_failure_reason
        if rendered := render_trace(run):
            metrics["agent_trace"] = rendered
    run.step = AgentStep.DONE
    routing = metrics if metrics is not None else {}
    record_runtime_routing_metrics(routing, run=run, answer_text=answer_text)
    plan = run.answer_plan
    return {
        "correction_categories": categories,
        "tool_budget": {"cost_units": run.tool_cost_units, "deep_research_calls": run.deep_research_calls},
        "routing": {
            "exposed_tools": sorted(plan.eligible_tool_names) if plan is not None else [],
            "promoted_tools": list(plan.promoted_tool_names) if plan is not None else [],
            "unavailable_promoted_tools": list(plan.unavailable_promoted_tool_names) if plan is not None else [],
            "called_tools": sorted(run.attempted_tools),
            "successful_tools": sorted(run.successful_tools),
            **{key: routing.get(f"routing_{key}", 0) for key in _ROUTING_COUNTS},
            "latency_ms": run.elapsed_ms(),
            "grounding_quality_score": routing.get("routing_grounding_quality_score", "unscored"),
        },
    }


def render_trace(run: AgentRun) -> str:
    lines = []
    outcomes = iter(run.outcomes)
    for event in run.step_records:
        if event.state == AgentStep.DONE or event.feature.endswith("_provider_attempt"):
            continue
        if event.tool_name:
            name = f"tool:{event.tool_name}"
            outcome = next(outcomes, None)
            attrs = dict(status=event.status, result=first_result_line(outcome.content) if outcome else "")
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


def steps_json(records: list[AgentStepRecord]) -> str:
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
    def arguments(raw: str) -> dict[str, Any]:
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    return diagnostic_json([
        {"tool": outcome.tool_name, "arguments": arguments(outcome.arguments), "content": outcome.content[:16_000],
         "status": str(outcome.status), "provenance": list(outcome.provenance)}
        for outcome in outcomes
    ])


def diagnostic_json(payload: object) -> str:
    return json.dumps(_sanitize(payload), ensure_ascii=True, indent=2, sort_keys=True, default=str)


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
