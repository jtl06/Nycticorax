"""Immutable planning and completion records shared with the agent's callers."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from nycti.llm.types import LLMUsage
    from nycti.market_reports import MarketReceipt


def render_reply_text(answer: str, receipts: tuple[str | MarketReceipt, ...]) -> str:
    """Render server receipts in order before the model's answer."""
    if not receipts:
        return answer
    sections = [item if isinstance(item, str) else item.text for item in receipts]
    return "\n\n".join([*sections, answer]).strip()


class AgentStep(StrEnum):
    MODEL = "model"
    TOOLS = "tools"
    FINALIZE = "finalize"
    DONE = "done"


class AnswerProfile(StrEnum):
    QUICK = "quick"
    GROUNDED = "grounded"
    DEEP = "deep"


class EvidenceMode(StrEnum):
    INTERNAL = "internal"
    CITED = "cited"


class StopReason(StrEnum):
    FINAL_TEXT = "final_text"
    DUPLICATE_TOOL_CALL = "duplicate_tool_call"
    EMPTY_TURN = "empty_turn"
    MODEL_TURN_BUDGET = "model_turn_budget"
    TOOL_CALL_BUDGET = "tool_call_budget"
    DEADLINE = "deadline"
    FINAL_ANSWER_WINDOW = "final_answer_window"
    PROVIDER_ERROR = "provider_error"
    CANCELLED = "cancelled"
    RUNTIME_ERROR = "runtime_error"


@dataclass(frozen=True, slots=True, repr=False)
class AgentReply:
    """Completed foreground run. Diagnostics and steps are internal, not public reply content."""
    answer: str
    metrics: dict[str, int | str] | None
    stop_reason: StopReason
    status: str
    usage: tuple[LLMUsage, ...] = ()
    steps: tuple[AgentStepRecord, ...] = ()
    sources: tuple[str, ...] = ()
    receipts: tuple[str | MarketReceipt, ...] = ()
    successful_tools: frozenset[str] = frozenset()
    correction_context: bool = False
    run_id: str | None = None
    corrections: int = 0
    procedure_ids: tuple[int, ...] = ()

    @property
    def text(self) -> str:
        return render_reply_text(self.answer, self.receipts)

    @property
    def reports(self) -> tuple[MarketReceipt, ...]:
        return tuple(r for r in self.receipts if not isinstance(r, str))


@dataclass(frozen=True, slots=True)
class AgentStepRecord:
    step_index: int
    state: AgentStep
    feature: str = ""
    requested_model: str = ""
    active_model: str = ""
    provider: str = ""
    attempt: int = 0
    tool_name: str = ""
    argument_hash: str = ""
    status: str = ""
    stop_reason: str = ""
    prompt_version: str = "agent-loop-v2"
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AgentBudget:
    max_model_turns: int = 6
    max_tool_calls: int = 12
    max_deep_research_calls: int = 1
    max_corrections: int = 4
    max_continuations: int = 1
    total_timeout_seconds: float = 45.0
    finalization_reserve_seconds: float = 8.0


@dataclass(frozen=True, slots=True)
class AnswerPlan:
    profile: AnswerProfile
    eligible_tool_names: frozenset[str]
    budget: AgentBudget
    reasoning_effort_override: str | None = None
    selection_reason: str = "ambiguous_default"
    explicit_override: bool = False
    promoted_tool_names: tuple[str, ...] = ()
    unavailable_promoted_tool_names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AgentOutputBudget:
    reply_tokens: int
    tool_followup_tokens: int
    final_tokens: int
    continuation_tokens: int
