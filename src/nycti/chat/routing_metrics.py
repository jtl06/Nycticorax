"""Cheap runtime routing counters. No benchmark data or evaluator is loaded."""
from __future__ import annotations

from typing import TYPE_CHECKING

from nycti.chat.contracts import AnswerProfile, EvidenceMode
from nycti.chat.tool_eligibility import READ_ONLY_TOOL_NAMES

if TYPE_CHECKING:
    from nycti.chat.run_state import AgentRun

# Stable names for dashboards and offline observation exports.  The live path
# records what it can know cheaply; answer-quality scores can also be supplied
# by a human or judge when replaying the labeled corpus.
ROUTING_TELEMETRY_SCHEMA: dict[str, str] = {
    "routing_exposed_tools": "Comma-separated direct tool schemas shown to the model.",
    "routing_exposed_tool_count": "Number of direct tool schemas shown to the model.",
    "routing_promoted_tools": "Comma-separated nonbinding relevance hints.",
    "routing_unavailable_promoted_tools": "Promoted tools unavailable in this runtime.",
    "routing_called_tools": "Comma-separated tools attempted by the model.",
    "routing_called_tool_count": "Number of distinct tools attempted by the model.",
    "routing_exposure_miss_count": "Promoted tools that were not reachable.",
    "routing_tool_call_miss_count": "One when tools were promoted but none were called.",
    "routing_grounding_expected": "One when this route is expected to use grounding evidence.",
    "routing_grounding_miss_count": "One when expected grounding produced no valid evidence.",
    "routing_latency_ms": "End-to-end agent latency in milliseconds.",
    "routing_grounding_quality_score": "0-100 citation-contract score for externally grounded answers, or unscored.",
}
_OVERRIDE_VALUES = {"yes": True, "true": True, "1": True, "no": False, "false": False, "0": False}


def record_runtime_routing_metrics(
    metrics: dict[str, int | str] | None, *, run: AgentRun, answer_text: str, latency_ms: int | None = None,
) -> dict[str, object]:
    if run.answer_plan is None:
        return {}
    plan = run.answer_plan
    promoted = frozenset(plan.promoted_tool_names) | frozenset(plan.unavailable_promoted_tool_names)
    called = frozenset(run.attempted_tools)
    override = (metrics or {}).get("routing_grounding_expected")
    if isinstance(override, int):
        expected = bool(override)
    elif isinstance(override, str) and override.casefold() in _OVERRIDE_VALUES:
        expected = _OVERRIDE_VALUES[override.casefold()]
    else:
        expected = plan.profile == AnswerProfile.DEEP or bool(promoted) or not called.isdisjoint(READ_ONLY_TOOL_NAMES)
    ledger = run.evidence
    quality: int | str
    if not ledger.items:
        quality = 0 if expected else "unscored"
    elif run.evidence_mode != EvidenceMode.CITED:
        quality = "unscored" if ledger.audit_answer(answer_text, researched=False).valid else 0
    else:
        researched = ledger.researched or plan.profile == AnswerProfile.DEEP
        quality = 100 if ledger.audit_answer(answer_text, researched=researched).valid else 0
    groups = {
        "exposed_tools": sorted(plan.eligible_tool_names),
        "promoted_tools": list(plan.promoted_tool_names),
        "unavailable_promoted_tools": list(plan.unavailable_promoted_tool_names),
        "called_tools": sorted(called),
        "successful_tools": sorted(run.successful_tools),
    }
    counters: dict[str, int | str] = {
        "exposure_miss_count": len(promoted - plan.eligible_tool_names),
        "tool_call_miss_count": int(bool(promoted and promoted.isdisjoint(called))),
        "latency_ms": run.elapsed_ms() if latency_ms is None else latency_ms,
        "grounding_expected": int(expected),
        "grounding_quality_score": quality,
        "grounding_miss_count": int(expected and quality == 0),
    }
    if metrics is not None:
        metrics.update({f"routing_{key}": value for key, value in counters.items()})
        for key, names in groups.items():
            metrics[f"routing_{key}"] = ", ".join(names) or "(none)"
            if key in {"exposed_tools", "called_tools", "successful_tools"}:
                metrics[f"routing_{key[:-1]}_count"] = len(names)
    return {**groups, **counters}
