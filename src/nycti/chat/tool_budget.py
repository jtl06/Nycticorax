from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from nycti.chat.tools.registry import Schedule, get_tool_spec, tool_schedule
from nycti.chat.tools.schemas import DEEP_RESEARCH_TOOL_NAME
from nycti.llm.tool_calls import call_signature

if TYPE_CHECKING:
    from nycti.llm.tool_calls import LLMToolCall
    from nycti.chat.run_state import AgentRun, ToolOutcome


@dataclass(frozen=True, slots=True)
class ToolBudgetSelection:
    executable: tuple[LLMToolCall, ...]
    skipped: tuple[tuple[LLMToolCall, str], ...]
    cost_units: int
    deep_research_calls: int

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


def available_tools_after_budget_skip(
    available_tool_names: Collection[str],
    selection: ToolBudgetSelection,
    *,
    remaining_cost_units: int,
) -> set[str]:
    if remaining_cost_units <= 0:
        return set()
    skipped_names = {call.name for call, _reason in selection.skipped}
    return set(available_tool_names) - skipped_names


def select_tool_calls_for_run(
    calls: Sequence[LLMToolCall],
    run: AgentRun,
) -> ToolBudgetSelection:
    return select_tool_calls_within_budget(
        calls,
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
) -> ToolBudgetSelection:
    """Reserve settings changes before dependent reads; otherwise keep request order."""

    executable: list[LLMToolCall] = []
    skipped: list[tuple[LLMToolCall, str]] = []
    cost_units = 0
    deep_research_calls = 0
    settings_skipped = False
    for call in sorted(calls, key=lambda item: tool_schedule(item.name) is not Schedule.SETTINGS):
        spec = get_tool_spec(call.name)
        schedule = tool_schedule(call.name)
        cost = max(spec.budget_cost_units if spec else 1, 1)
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

    return ToolBudgetSelection(tuple(executable), tuple(skipped), cost_units, deep_research_calls)
