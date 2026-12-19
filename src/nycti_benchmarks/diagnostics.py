from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math

from nycti.agent_trace import diagnostic_steps
from nycti.market_receipts import RECEIPTS_KEY
from nycti.market_models import finite_number

_NONE_METRIC_VALUES = frozenset({"", "(none)", "none", "null", "n/a"})


def _tool_names(value: object) -> tuple[str, ...]:
    if not isinstance(value, str) or value.strip().casefold() in _NONE_METRIC_VALUES:
        return ()
    return tuple(name.strip() for name in value.split(",") if name.strip())


def extract_called_tools(metrics: Mapping[str, int | str]) -> tuple[str, ...]:
    if names := _tool_names(metrics.get("routing_called_tools")):
        return names
    # Older traces may have only the message transcript, not the routing counters.
    return tuple(
        name
        for message in diagnostic_steps(metrics.get("_diagnostic_agent_messages_json"))
        for call in diagnostic_steps(message.get("tool_calls"))
        if isinstance(function := call.get("function"), dict)
        and isinstance(name := function.get("name"), str) and name
    )


def extract_successful_tools(metrics: Mapping[str, int | str]) -> tuple[str, ...]:
    return _tool_names(metrics.get("routing_successful_tools")) or tuple(
        name for step in diagnostic_steps(metrics.get("_diagnostic_agent_steps_json"))
        if isinstance(name := step.get("tool_name"), str) and str(step.get("status", "")).casefold() == "ok"
    )


def _receipts(metrics: Mapping[str, int | str]) -> list[dict]:
    try:
        data = json.loads(str(metrics.get(RECEIPTS_KEY, "[]")))
    except (ValueError, TypeError, OverflowError):
        return []
    return data if isinstance(data, list) and all(isinstance(r, dict) for r in data) else []


def report_values(metrics: Mapping[str, int | str], *, view: str) -> dict[str, float | None]:
    """One delivered basket, not ticker mentions in prose or a proposed tool call."""
    receipts = _receipts(metrics)
    if len(receipts) != 1 or receipts[0].get("view") != view:
        return {}
    rows = receipts[0].get("rows")
    if not isinstance(rows, list):
        return {}
    values: dict[str, float | None] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(symbol := row.get("symbol"), str) or symbol in values:
            return {}
        price = row.get("price")
        if price is None and row.get("unavailable"):
            values[symbol] = None
        elif finite_number(price) and price > 0 and not row.get("unavailable"):
            if view == "performance":
                change = row.get("percent")
                if not finite_number(change):
                    return {}
                values[symbol] = round(change, 2)  # Match the chart's displayed precision.
            else:
                values[symbol] = price
        else:
            return {}
    return values


def _priced(receipt: dict) -> bool:
    if not isinstance(receipt.get("rows"), list):
        return False
    field = "market_cap" if receipt.get("view") == "valuation" else "price"
    return any(
        isinstance(row, dict) and not row.get("unavailable") and finite_number(price := row.get(field)) and price > 0
        for row in receipt["rows"]
    )


def grounding_passed(metrics: Mapping[str, int | str]) -> bool:
    # An authoritative report needs its own evidence, regardless of a surrounding model answer.
    if (numeric_metric(metrics.get("server_rendered_reply_count")) or 0) > 0 and (
        RECEIPTS_KEY in metrics or "market_report_success_count" in metrics
    ):
        receipts = _receipts(metrics)
        return (bool(receipts) and all(map(_priced, receipts))
                and (numeric_metric(metrics.get("market_report_success_count")) or 0) > 0)
    quality = numeric_metric(metrics.get("routing_grounding_quality_score"))
    if quality is not None:
        return quality >= 100
    evidence_count = numeric_metric(metrics.get("evidence_item_count")) or 0
    if evidence_count < 1:
        return False
    failure_metrics = (
        "evidence_audit_failure_count",
        "evidence_unknown_citation_count",
        "evidence_unprovenanced_url_count",
        "evidence_missing_citation_count",
    )
    return all(
        (numeric_metric(metrics.get(name)) or 0) == 0
        for name in failure_metrics
    )


def observed_tool_call_count(
    metrics: Mapping[str, int | str],
    called_tools: Sequence[str],
) -> int:
    for name in ("agent_tool_call_count", "tool_call_count"):
        value = numeric_metric(metrics.get(name))
        if value is not None and value >= 0:
            return int(value)
    return len(called_tools)


def infrastructure_error(
    *,
    error: str,
    metrics: Mapping[str, int | str],
) -> str:
    if error.strip():
        return error.strip()
    stop_reason = str(metrics.get("agent_stop_reason", "")).strip().casefold()
    final_status = str(metrics.get("agent_final_status", "")).strip().casefold()
    model_turns = numeric_metric(metrics.get("agent_model_turn_count"))
    provider_errors = numeric_metric(metrics.get("agent_provider_error_count")) or 0
    timeouts = numeric_metric(metrics.get("tool_timeout_count")) or 0
    if timeouts > 0 and not extract_successful_tools(metrics):
        return f"tool infrastructure timed out ({int(timeouts)} call(s))"
    if stop_reason == "provider_error" and (
        model_turns is None or model_turns == 0 or final_status == "fallback"
    ):
        return "foreground model provider failed before a usable answer"
    if provider_errors > 0 and model_turns == 0:
        return "foreground model provider failed before the first usable turn"
    failure_reason = str(metrics.get("agent_final_failure_reason", "")).strip()
    if final_status == "fallback" and failure_reason:
        return f"agent run ended in infrastructure fallback: {failure_reason}"
    for metric_name in ("stock_quote_status", "price_history_status"):
        observed = str(metrics.get(metric_name, "")).strip().casefold()
        if observed in {"missing_key", "data_error", "http_error"}:
            return f"tool provider failed ({metric_name}={observed})"
    deep_status = str(metrics.get("deep_research_status", "")).strip().casefold()
    deep_sources = numeric_metric(metrics.get("deep_research_source_count")) or 0
    if deep_status == "error" and deep_sources == 0:
        return "deep-research providers returned no usable evidence"
    return ""


def numeric_metric(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None
