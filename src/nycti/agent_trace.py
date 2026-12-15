"""Project the run's ordered events into the existing diagnostics, without another span log."""
from __future__ import annotations

import json
from typing import Any

from nycti.market_receipts import RECEIPT_KEY, merge_report_receipt
from nycti.chat.orchestrator_support import first_result_line, increment_metric
from nycti.chat.run_state import AgentRun, AgentStep, AgentStepRecord, ToolOutcome


def project_step(step: AgentStepRecord, metrics: dict[str, int | str]) -> None:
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
    increment_metric(metrics, "tool_evidence_raw_chars", raw)
    increment_metric(metrics, "tool_evidence_model_chars", model_chars)
    increment_metric(metrics, "tool_evidence_saved_chars", raw - model_chars)
    for key, value in outcome.metrics.items():
        if key == RECEIPT_KEY:
            merge_report_receipt(metrics, str(value))
        elif key == "stock_quote_success_symbol_count" and isinstance(value, int):
            metrics[key] = max(int(metrics.get(key, 0)), value)
        elif isinstance(value, int):
            increment_metric(metrics, key, value)
        else:
            metrics[key] = value


def diagnostic_steps(serialized: object) -> list[dict[str, Any]]:
    """Decode saved step events for replays, diagnostics and procedural learning."""
    if isinstance(serialized, str):
        try:
            serialized = json.loads(serialized)
        except json.JSONDecodeError:
            return []
    return [row for row in serialized if isinstance(row, dict)] if isinstance(serialized, list) else []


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
            name = {"chat_reply_final": "chat_final", "chat_reply_continuation": "chat_continuation"}.get(
                event.feature, "chat_turn",
            )
            attrs = dict(model=event.active_model, feature=event.feature, tokens=event.total_tokens,
                         tool_calls=event.details.get("tool_calls"))
        values = []
        for key, value in attrs.items():
            text = str(value).strip() if value is not None else ""
            if text:
                values.append(f"{key}=" + (text[:68].rstrip() + " [truncated]" if len(text) > 80 else text))
        suffix = f" ({', '.join(values)})" if values else ""
        lines.append(f"{name}: {max(event.latency_ms, 0)}ms{suffix}")
    return "\n".join(lines)
