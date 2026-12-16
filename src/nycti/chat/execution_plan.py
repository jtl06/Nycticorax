"""Resolve request-wide policy before starting the mutable turn loop. No provider calls."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
from typing import TYPE_CHECKING

from nycti.chat.run_state import AgentBudget, AgentOutputBudget, AgentPermissions, AnswerPlan, AnswerProfile
from nycti.chat.tool_eligibility import select_answer_plan
from nycti.llm.responses_adapter import should_use_responses_api

if TYPE_CHECKING:
    from nycti.config import Settings


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    model: str
    answer: AnswerPlan
    permissions: AgentPermissions
    output: AgentOutputBudget

    def record(self, metrics: dict[str, int | str], schemas: list[dict[str, object]]) -> None:
        """Record the initial exposure, before a tool session can spend its budget."""
        plan, budget = self.answer, self.output
        metrics.update(
            _diagnostic_tool_schemas_json=json.dumps(schemas, ensure_ascii=True, indent=2, sort_keys=True),
            chat_model=self.model,
            answer_profile=str(plan.profile),
            answer_profile_reason=plan.selection_reason,
            answer_profile_explicit="yes" if plan.explicit_override else "no",
            answer_reasoning_effort_override=plan.reasoning_effort_override or "configured-default",
            answer_timeout_seconds=str(plan.budget.total_timeout_seconds),
            answer_reply_token_budget=budget.reply_tokens,
            answer_tool_followup_token_budget=budget.tool_followup_tokens,
            answer_final_token_budget=budget.final_tokens,
            answer_continuation_token_budget=budget.continuation_tokens,
            exposed_tool_count=len(plan.eligible_tool_names),
            exposed_tools=", ".join(sorted(plan.eligible_tool_names)) or "(none)",
        )
        metrics.setdefault("tool_call_count", 0)


def resolve_execution_plan(
    settings: Settings, *, request_text: str, context_text: str, guild_id: int | None,
    channel_id: int | None, source_message_id: int | None, default_budget: AgentBudget,
    depth_override: AnswerProfile | str | None, default_model: str, provider_name: str,
    tool_runner: object, tool_allowlist: frozenset[str] | None,
) -> ExecutionPlan:
    answer, permissions = select_answer_plan(
        request_text=request_text, context_text=context_text, guild_id=guild_id,
        default_budget=default_budget, depth_override=depth_override,
    )
    answer = constrain_answer_plan_to_runtime(
        answer, tool_runner, guild_id=guild_id, channel_id=channel_id,
        source_message_id=source_message_id, tool_allowlist=tool_allowlist,
    )
    model = default_model
    if answer.profile == AnswerProfile.QUICK:
        model = getattr(settings, "openai_quick_model", None) or model
    elif answer.profile == AnswerProfile.DEEP:
        model = getattr(settings, "openai_deep_model", None) or model
    effort = None
    if should_use_responses_api(provider_name=provider_name, model=model):
        effort = answer.reasoning_effort_override or getattr(settings, "openai_reasoning_effort", None)
    output = agent_output_budget(settings, answer.profile, hidden_reasoning_effort=effort)
    return ExecutionPlan(model, answer, permissions, output)


def constrain_answer_plan_to_runtime(
    answer_plan: AnswerPlan, tool_runner: object, *, guild_id: int | None, channel_id: int | None,
    source_message_id: int | None, tool_allowlist: frozenset[str] | None = None,
) -> AnswerPlan:
    availability = getattr(getattr(tool_runner, "executor", None), "available_tool_names", None)
    eligible = answer_plan.eligible_tool_names
    unavailable: tuple[str, ...] = ()
    if callable(availability):
        available = availability(guild_id=guild_id, channel_id=channel_id, source_message_id=source_message_id)
        eligible = eligible.intersection(available)
        unavailable = tuple(name for name in answer_plan.promoted_tool_names if name not in available)
    # A deliberate follow-up restriction is not a missing provider capability.
    if tool_allowlist is not None:
        eligible = eligible.intersection(tool_allowlist)
    return replace(
        answer_plan, eligible_tool_names=eligible,
        promoted_tool_names=tuple(name for name in answer_plan.promoted_tool_names if name in eligible),
        unavailable_promoted_tool_names=unavailable,
    )


def agent_output_budget(
    settings: Settings, answer_profile: AnswerProfile | None = None, *, hidden_reasoning_effort: str | None = None,
) -> AgentOutputBudget:
    if answer_profile == AnswerProfile.QUICK:
        return AgentOutputBudget(reply_tokens=700, tool_followup_tokens=1200, final_tokens=1400, continuation_tokens=500)
    reply = max(settings.max_completion_tokens, 700)
    if hidden_reasoning_effort == "high":
        # Hidden reasoning consumes the same completion allowance as visible text.
        reply = max(reply, 4096)
        return AgentOutputBudget(
            reply_tokens=reply, tool_followup_tokens=max(reply, 6144),
            final_tokens=max(reply, 6144), continuation_tokens=4096,
        )
    return AgentOutputBudget(
        reply_tokens=reply, tool_followup_tokens=max(reply, 1400), final_tokens=max(reply, 2000),
        continuation_tokens=700,
    )
