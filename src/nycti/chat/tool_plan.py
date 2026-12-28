"""Plan a batch without spending the budget or writing to the model transcript."""
from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from nycti.chat.tool_io import ToolOutcome, ToolStatus
from nycti.chat.tools.registry import Schedule, get_tool_spec, tool_schedule
from nycti.chat.tools.schemas import DEEP_RESEARCH_TOOL_NAME, GET_CHANNEL_CONTEXT_TOOL_NAME
from nycti.llm.tool_calls import LLMToolCall, call_signature

if TYPE_CHECKING:
    from nycti.chat.run_state import AgentRun


@dataclass(frozen=True, slots=True)
class ToolBatch:
    executable: tuple[LLMToolCall, ...]
    skipped: tuple[tuple[LLMToolCall, str], ...]  # Budget or deadline.
    cost_units: int
    deep_research_calls: int
    rejected: tuple[tuple[LLMToolCall, str, str], ...] = ()  # Policy: call, reason, metric.

    def remaining_names(self, names: Collection[str], remaining_cost_units: int) -> set[str]:
        return set(names).difference(call.name for call, _ in self.skipped) if remaining_cost_units else set()

    def reconcile(self, outcomes: Sequence[ToolOutcome]) -> list[ToolOutcome]:
        """Match the full call, rejecting even a valid receipt if its ID was reused."""
        counts = Counter(o.call.id for o in outcomes)
        unique = {o.call.id: o for o in outcomes if counts[o.call.id] == 1}
        return [match for call in self.executable if (match := unique.get(call.id)) and match.call == call]

    def reserve(self, run: AgentRun) -> None:
        """Reserve only scheduled calls. A timeout spends the budget even without a receipt."""
        run.tool_attempts.update(map(call_signature, self.executable))
        run.tool_cost_units += self.cost_units
        run.deep_research_calls += self.deep_research_calls

    def release_invalid_research(self, run: AgentRun, outcomes: Sequence[ToolOutcome]) -> None:
        """Only reconciled input errors return the separate research allowance, never cost units."""
        if self.deep_research_calls:
            run.deep_research_calls -= sum(
                o.call.name == DEEP_RESEARCH_TOOL_NAME
                and o.result.metrics.get("deep_research_status") in ("invalid_arguments", "invalid_inputs")
                for o in outcomes
            )


def _blocked_attempts(run: AgentRun) -> tuple[set[tuple[str, str]], set[str]]:
    """An invalid input can be corrected once. Only a transient read can be repeated as-is."""
    blocked = set(run.tool_attempts)
    attempted = run.attempted_tools
    for outcome in run.outcomes:
        result = outcome.result
        if result.status != ToolStatus.ERROR:
            continue
        spec = get_tool_spec(outcome.call.name)
        signature = call_signature(outcome.call)
        if result.input_rejected:
            if spec and spec.once_per_run and sum(n for (name, _), n in run.tool_attempts.items() if name == spec.name) == 1:
                attempted.discard(spec.name)  # The rejected signature itself stays blocked.
        elif result.retryable and spec and spec.read_only and not spec.once_per_run and run.tool_attempts[signature] == 1:
            blocked.discard(signature)
    return blocked, attempted


def plan_tool_batch(
    run: AgentRun, tool_calls: Sequence[LLMToolCall], available_tool_names: Collection[str],
) -> ToolBatch:
    """Filter by authority and prior attempts before allocating any scarce slots."""
    rejected: list[tuple[LLMToolCall, str, str]] = []
    fresh: list[LLMToolCall] = []
    signatures, attempted = _blocked_attempts(run)
    for call in tool_calls:
        signature = call_signature(call)
        spec = get_tool_spec(call.name)
        if call.name not in available_tool_names:
            reason, metric = ("Rejected because this tool was not authorized for the current request.",
                              "unauthorized_tool_call_count")
        elif signature in signatures:
            reason, metric = "Skipped exact duplicate tool call; use the earlier result.", "duplicate_tool_call_count"
        elif spec and spec.once_per_run and call.name in attempted:
            reason = f"Skipped because {call.name} is limited to one call per response. Use the earlier result."
            metric = ("repeated_channel_context_call_count" if call.name == GET_CHANNEL_CONTEXT_TOOL_NAME
                      else "duplicate_tool_call_count")
        else:
            attempted.add(call.name)
            signatures.add(signature)
            fresh.append(call)
            continue
        rejected.append((call, reason, metric))
    return select_tool_calls_within_budget(
        fresh, rejected=tuple(rejected),
        remaining_cost_units=run.remaining_tool_cost_units(),
        remaining_deep_research_calls=run.remaining_deep_research_calls(),
        remaining_work_seconds=run.work_seconds_remaining(),
    )


def select_tool_calls_within_budget(
    calls: Sequence[LLMToolCall],
    *,
    remaining_cost_units: int,
    remaining_deep_research_calls: int,
    remaining_work_seconds: float | None = None,
    rejected: tuple[tuple[LLMToolCall, str, str], ...] = (),
) -> ToolBatch:
    """Reserve settings changes before dependent reads; otherwise keep request order."""

    executable: list[LLMToolCall] = []
    skipped: list[tuple[LLMToolCall, str]] = []
    cost_units = 0
    deep_research_calls = 0
    settings_skipped = False
    for call in sorted(calls, key=lambda item: tool_schedule(item.name) is not Schedule.SETTINGS):
        spec = get_tool_spec(call.name)
        schedule = spec.schedule if spec else Schedule.INDEPENDENT
        cost = spec.budget_cost_units if spec else 1
        research = call.name == DEEP_RESEARCH_TOOL_NAME
        if settings_skipped and schedule is Schedule.AFTER_SETTINGS:
            reason = "a required settings change was outside the tool budget."
        elif research and deep_research_calls >= remaining_deep_research_calls:
            reason = "the per-run deep-research limit was reached."
        elif spec and remaining_work_seconds is not None and remaining_work_seconds < spec.min_work_seconds_to_start:
            reason = "too little work time remains to start this expensive tool; answer from existing evidence."
        elif cost_units + cost > remaining_cost_units:
            reason = "the weighted tool-call budget was exhausted."
        else:
            executable.append(call)
            cost_units += cost
            deep_research_calls += int(research)
            continue
        skipped.append((call, "Skipped because " + reason))
        settings_skipped |= schedule is Schedule.SETTINGS

    return ToolBatch(tuple(executable), tuple(skipped), cost_units, deep_research_calls, rejected)
