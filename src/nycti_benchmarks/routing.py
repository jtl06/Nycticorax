from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
from statistics import fmean
from typing import Sequence

from nycti.chat.tool_eligibility import select_answer_plan
from nycti_benchmarks import benchmark_file

DEFAULT_ROUTING_CORPUS = benchmark_file("routing_cases.json")
GROUNDING_QUALITY_PASS_SCORE = 0.8

_CASE_STRINGS = ("id", "prompt", "category")
_CASE_SETS = ("required_exposed_tools", "acceptable_called_tools", "expected_promoted_tools")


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
    plans = ((case, select_answer_plan(request_text=case.prompt, guild_id=guild_id)) for case in cases)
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
