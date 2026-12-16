"""Resolve request-wide policy before starting the mutable turn loop. No provider calls."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
from typing import TYPE_CHECKING

from nycti.chat.contracts import AgentBudget, AgentOutputBudget, AnswerPlan, AnswerProfile, EvidenceMode
from nycti.chat.tool_io import RequestScope
from nycti.chat.tool_eligibility import select_answer_plan
from nycti.llm.responses_adapter import should_use_responses_api
from nycti.prompts import format_available_tool_guidance

if TYPE_CHECKING:
    from nycti.config import Settings


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class Conversation:
    """Fully prepared input. No provider, Discord client or database handle crosses this boundary."""

    scope: RequestScope
    chat_model: str
    messages: list[dict[str, object]]
    request_text: str
    request_context_text: str = ""
    market_watchlist_symbols: tuple[str, ...] = ()
    required_quote_symbols: tuple[str, ...] = ()
    depth_override: AnswerProfile | str | None = None
    request_started_at: float | None = None
    evidence_mode: EvidenceMode = EvidenceMode.INTERNAL
    tool_allowlist: frozenset[str] | None = None


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    model: str
    answer: AnswerPlan
    output: AgentOutputBudget

    def initial_messages(self, request: Conversation) -> list[dict[str, object]]:
        messages = list(request.messages)
        if self.answer.eligible_tool_names:
            guidance = format_available_tool_guidance(
                available_tool_names=set(self.answer.eligible_tool_names), answer_profile=self.answer.profile,
                promoted_tool_names=self.answer.promoted_tool_names,
                market_watchlist_symbols=request.market_watchlist_symbols,
                required_quote_symbols=request.required_quote_symbols,
            )
            messages.append({"role": "user", "content": guidance})
        return messages

    def record(self, metrics: dict[str, int | str], schemas: list[dict[str, object]]) -> None:
        """Record the initial exposure, before a tool session can spend its budget."""
        plan, budget = self.answer, self.output
        metrics.update(
            _diagnostic_tool_schemas_json=json.dumps(schemas, sort_keys=True),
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
    settings: Settings, request: Conversation, *, default_budget: AgentBudget, provider_name: str,
    available: frozenset[str],
) -> ExecutionPlan:
    answer = select_answer_plan(
        request_text=request.request_text, guild_id=request.scope.guild_id,
        default_budget=default_budget, depth_override=request.depth_override,
    )
    answer = constrain_answer_plan_to_runtime(answer, available, tool_allowlist=request.tool_allowlist)
    model = request.chat_model
    if answer.profile == AnswerProfile.QUICK:
        model = getattr(settings, "openai_quick_model", None) or model
    elif answer.profile == AnswerProfile.DEEP:
        model = getattr(settings, "openai_deep_model", None) or model
    effort = None
    if should_use_responses_api(provider_name=provider_name, model=model):
        effort = answer.reasoning_effort_override or getattr(settings, "openai_reasoning_effort", None)
    output = agent_output_budget(settings, answer.profile, hidden_reasoning_effort=effort)
    return ExecutionPlan(model, answer, output)


def constrain_answer_plan_to_runtime(
    answer_plan: AnswerPlan, available: frozenset[str], *, tool_allowlist: frozenset[str] | None = None,
) -> AnswerPlan:
    eligible = answer_plan.eligible_tool_names.intersection(available)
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
