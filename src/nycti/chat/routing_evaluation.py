from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
from statistics import fmean
from typing import TYPE_CHECKING, Sequence

from nycti.chat.run_state import AnswerProfile, EvidenceMode
from nycti.chat.tool_eligibility import READ_ONLY_TOOL_NAMES, select_answer_plan

if TYPE_CHECKING:
    from nycti.chat.run_state import AgentRun

DEFAULT_ROUTING_CORPUS = Path(__file__).resolve().parents[3] / "benchmarks" / "routing_cases.json"
GROUNDING_QUALITY_PASS_SCORE = 0.8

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
_CASE_STRINGS = ("id", "prompt", "category")
_CASE_SETS = ("required_exposed_tools", "acceptable_called_tools", "expected_promoted_tools")
_OVERRIDE_VALUES = {"yes": True, "true": True, "1": True, "no": False, "false": False, "0": False}


@dataclass(frozen=True, slots=True)
class RoutingCase:
    case_id: str
    prompt: str
    category: str
    grounding_required: bool
    required_exposed_tools: frozenset[str]
    acceptable_called_tools: frozenset[str]
    expected_promoted_tools: frozenset[str]


@dataclass(frozen=True, slots=True)
class RoutingObservation:
    case_id: str
    exposed_tool_names: frozenset[str]
    promoted_tool_names: frozenset[str]
    called_tool_names: frozenset[str] | None = None
    latency_ms: int | None = None
    grounding_quality_score: float | None = None


@dataclass(frozen=True, slots=True)
class RoutingEvaluationMetrics:
    case_count: int
    exposure_miss_count: int
    promotion_miss_count: int
    unexpected_promotion_count: int
    observed_call_count: int
    call_miss_count: int
    observed_latency_count: int
    mean_latency_ms: float | None
    observed_quality_count: int
    mean_grounding_quality: float | None
    grounding_quality_pass_rate: float | None

    def as_dict(self) -> dict[str, int | float | None]:
        return asdict(self)


def load_routing_corpus(path: Path = DEFAULT_ROUTING_CORPUS) -> tuple[RoutingCase, ...]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
        raise ValueError("Routing corpus must contain a cases array")
    cases = tuple(_parse_case(value) for value in raw["cases"])
    if len({case.case_id for case in cases}) != len(cases):
        raise ValueError("Routing corpus case IDs must be unique")
    return cases


def _parse_case(value: object) -> RoutingCase:
    if not isinstance(value, dict):
        raise ValueError("Each routing case must be an object")
    strings: dict[str, str] = {}
    for key in _CASE_STRINGS:
        if not isinstance(item := value.get(key), str) or not item.strip():
            raise ValueError(f"Routing case field {key} must be a non-empty string")
        strings[key] = item.strip()
    if not isinstance(grounding_required := value.get("grounding_required"), bool):
        raise ValueError(f"Routing case {strings['id']} must declare grounding_required")
    sets: dict[str, frozenset[str]] = {}
    for key in _CASE_SETS:
        items = value.get(key, [])
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            raise ValueError(f"Routing case field {key} must be an array of strings")
        sets[key] = frozenset(item for item in items if item)
    return RoutingCase(case_id=strings["id"], prompt=strings["prompt"], category=strings["category"],
                       grounding_required=grounding_required, **sets)


def observe_static_routes(cases: Sequence[RoutingCase], *, guild_id: int | None = 1) -> tuple[RoutingObservation, ...]:
    plans = ((case, select_answer_plan(request_text=case.prompt, guild_id=guild_id)[0]) for case in cases)
    return tuple(RoutingObservation(case_id=case.case_id, exposed_tool_names=plan.eligible_tool_names,
                                    promoted_tool_names=frozenset(plan.promoted_tool_names)) for case, plan in plans)


def evaluate_routing(cases: Sequence[RoutingCase], observations: Sequence[RoutingObservation]) -> RoutingEvaluationMetrics:
    by_id = {observation.case_id: observation for observation in observations}
    if len(by_id) != len(observations):
        raise ValueError("Routing observations must have unique case IDs")
    if unknown_ids := set(by_id) - {case.case_id for case in cases}:
        raise ValueError(f"Unknown routing observation IDs: {sorted(unknown_ids)}")
    pairs = [(case, by_id.get(case.case_id)) for case in cases]
    seen = [(case, observation) for case, observation in pairs if observation is not None]
    called = [(case, observation.called_tool_names) for case, observation in seen
              if observation.called_tool_names is not None]
    latencies = [max(observation.latency_ms, 0) for _, observation in seen if observation.latency_ms is not None]
    scores = [observation.grounding_quality_score for _, observation in seen
              if observation.grounding_quality_score is not None]
    if any(not 0.0 <= score <= 1.0 for score in scores):
        raise ValueError("Grounding quality scores must be between 0 and 1")
    return RoutingEvaluationMetrics(
        case_count=len(cases),
        exposure_miss_count=sum(observation is None or not case.required_exposed_tools <= observation.exposed_tool_names
                                for case, observation in pairs),
        promotion_miss_count=sum(not case.expected_promoted_tools <= observation.promoted_tool_names
                                 for case, observation in seen),
        unexpected_promotion_count=sum(not case.grounding_required and bool(observation.promoted_tool_names)
                                       for case, observation in seen),
        observed_call_count=len(called),
        call_miss_count=sum(case.grounding_required and case.acceptable_called_tools.isdisjoint(names)
                            and bool(case.acceptable_called_tools) for case, names in called),
        observed_latency_count=len(latencies),
        mean_latency_ms=fmean(latencies) if latencies else None,
        observed_quality_count=len(scores),
        mean_grounding_quality=fmean(scores) if scores else None,
        grounding_quality_pass_rate=(
            sum(score >= GROUNDING_QUALITY_PASS_SCORE for score in scores) / len(scores) if scores else None
        ),
    )


def record_runtime_routing_metrics(metrics: dict[str, int | str] | None, *, run: AgentRun, answer_text: str) -> None:
    if metrics is None or run.answer_plan is None:
        return
    plan = run.answer_plan
    promoted = frozenset(plan.promoted_tool_names) | frozenset(plan.unavailable_promoted_tool_names)
    called = frozenset(run.attempted_tools)
    override = metrics.get("routing_grounding_expected")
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
    metrics.update(
        routing_exposed_tools=", ".join(sorted(plan.eligible_tool_names)) or "(none)",
        routing_exposed_tool_count=len(plan.eligible_tool_names),
        routing_promoted_tools=", ".join(plan.promoted_tool_names) or "(none)",
        routing_unavailable_promoted_tools=", ".join(plan.unavailable_promoted_tool_names) or "(none)",
        routing_called_tools=", ".join(sorted(called)) or "(none)",
        routing_called_tool_count=len(called),
        routing_successful_tools=", ".join(sorted(run.successful_tools)) or "(none)",
        routing_successful_tool_count=len(run.successful_tools),
        routing_exposure_miss_count=len(promoted - plan.eligible_tool_names),
        routing_tool_call_miss_count=int(bool(promoted and promoted.isdisjoint(called))),
        routing_latency_ms=run.elapsed_ms(),
        routing_grounding_expected=int(expected),
        routing_grounding_quality_score=quality,
        routing_grounding_miss_count=int(expected and quality == 0),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate Nycti's labeled routing corpus")
    parser.add_argument("corpus", nargs="?", type=Path, default=DEFAULT_ROUTING_CORPUS)
    args = parser.parse_args(argv)
    cases = load_routing_corpus(args.corpus)
    result = evaluate_routing(cases, observe_static_routes(cases))
    print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
    return int(result.exposure_miss_count > 0)


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
