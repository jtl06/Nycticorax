from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from nycti.chat.evidence import EvidenceLedger
    from nycti.llm.types import LLMUsage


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


class ToolStatus(StrEnum):
    OK = "ok"
    EMPTY = "empty"
    ERROR = "error"


class CorrectionKind(StrEnum):
    DUPLICATE_TOOL = "duplicate_tool"
    EMPTY_TURN = "empty_turn"
    ANSWER_REPAIR = "answer_repair"


@dataclass(frozen=True, slots=True, repr=False)
class AgentReply:
    """Completed foreground run. Diagnostics and steps are internal, not public reply content."""
    text: str
    metrics: dict[str, int | str] | None
    stop_reason: StopReason
    status: str
    usage: tuple[LLMUsage, ...] = ()
    steps: tuple[AgentStepRecord, ...] = ()
    sources: tuple[str, ...] = ()
    correction_context: bool = False


@dataclass(slots=True)
class ToolExecutionResult:
    content: str
    status: ToolStatus
    metrics: dict[str, int | str] = field(default_factory=dict)
    provenance: tuple[str, ...] = ()
    retryable: bool = False
    usage_records: tuple[LLMUsage, ...] = ()
    direct_reply: str = ""
    terminal: bool = False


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
class AgentPermissions:
    """Compatibility marker; writes are authorized only by confirmed capabilities."""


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


@dataclass(slots=True)
class ToolOutcome:
    call_id: str
    tool_name: str
    arguments: str
    status: ToolStatus
    content: str
    metrics: dict[str, int | str] = field(default_factory=dict)
    provenance: tuple[str, ...] = ()
    retryable: bool = False
    latency_ms: int = 0
    usage_records: tuple[LLMUsage, ...] = ()
    direct_reply: str = ""
    terminal: bool = False

    def model_content(self) -> str:
        if self.content.strip():
            return self.content.strip()
        return f"{self.tool_name} returned no usable result."


@dataclass(slots=True)
class AgentRun:
    messages: list[dict[str, object]]
    request_text: str = ""
    budget: AgentBudget = field(default_factory=AgentBudget)
    permissions: AgentPermissions = field(default_factory=AgentPermissions)
    answer_plan: AnswerPlan | None = None
    evidence_mode: EvidenceMode = EvidenceMode.INTERNAL
    metrics: dict[str, int | str] | None = field(default=None, repr=False, kw_only=True)
    run_id: str = field(default_factory=lambda: uuid4().hex)
    started_at: float = field(default_factory=time.perf_counter)
    step: AgentStep = AgentStep.MODEL
    stop_reason: StopReason | None = None
    model_turns: int = 0
    tool_calls: int = 0
    tool_cost_units: int = 0
    deep_research_calls: int = 0
    corrections: int = 0
    correction_kinds: set[CorrectionKind] = field(default_factory=set)
    continuations: int = 0
    seen_tool_signatures: set[str] = field(default_factory=set)
    attempted_tools: set[str] = field(default_factory=set)
    successful_tools: set[str] = field(default_factory=set)
    evidence_guidance_message: dict[str, object] | None = field(default=None, repr=False)
    outcomes: list[ToolOutcome] = field(default_factory=list)
    step_records: list[AgentStepRecord] = field(default_factory=list)
    usage_records: list[LLMUsage] = field(default_factory=list)
    final_status: str = "running"
    final_failure_reason: str = ""

    _ledger: tuple[tuple[ToolOutcome, ...], EvidenceLedger] | None = field(default=None, init=False, repr=False)

    def record_outcome(self, outcome: ToolOutcome) -> None:
        import hashlib
        from nycti.procedures.recipe import argument_field_names

        if outcome.status == ToolStatus.OK:
            self.successful_tools.add(outcome.tool_name)
        self.outcomes.append(outcome)
        self.usage_records.extend(outcome.usage_records)
        self.add_step_record(
            state=AgentStep.TOOLS,
            tool_name=outcome.tool_name,
            argument_hash=hashlib.sha256(outcome.arguments.encode()).hexdigest(),
            status=str(outcome.status),
            latency_ms=outcome.latency_ms,
            details={
                "retryable": outcome.retryable,
                "provenance": list(outcome.provenance),
                "batch_index": self.model_turns,
                "argument_fields": list(argument_field_names(outcome.arguments)),
            },
        )

    @property
    def evidence(self) -> EvidenceLedger:
        outcomes = tuple(self.outcomes)
        if self._ledger is None or self._ledger[0] != outcomes:
            from nycti.chat.evidence import build_evidence_ledger

            self._ledger = outcomes, build_evidence_ledger(outcomes)
        return self._ledger[1]

    def work_seconds_remaining(self) -> float:
        deadline = self.started_at + self.budget.total_timeout_seconds
        return max(deadline - self.budget.finalization_reserve_seconds - time.perf_counter(), 0.0)

    def final_seconds_remaining(self) -> float:
        deadline = self.started_at + self.budget.total_timeout_seconds
        return max(deadline - time.perf_counter(), 0.0)

    def can_start_model_turn(self) -> bool:
        return self.model_turns < self.budget.max_model_turns and self.work_seconds_remaining() > 0

    def should_finalize_from_evidence(self) -> bool:
        if not self.successful_tools or self.model_turns < 2:
            return False
        # Use completed logical calls, not their duplicate provider-attempt records.
        times = [s.latency_ms for s in self.step_records
                 if s.feature == "chat_reply" and s.status == "ok"]
        return len(times) >= 2 and self.work_seconds_remaining() * 1000 < sum(times[-2:]) / 2

    def remaining_tool_calls(self) -> int:
        """Compatibility alias for the remaining weighted tool budget."""
        return self.remaining_tool_cost_units()

    def remaining_tool_cost_units(self) -> int:
        return max(self.budget.max_tool_calls - self.tool_cost_units, 0)

    def remaining_deep_research_calls(self) -> int:
        return max(
            self.budget.max_deep_research_calls - self.deep_research_calls,
            0,
        )

    def use_correction(self, kind: CorrectionKind) -> bool:
        if kind in self.correction_kinds or self.corrections >= self.budget.max_corrections:
            return False
        self.corrections += 1
        self.correction_kinds.add(kind)
        return True

    def add_step_record(self, **values: Any) -> None:
        record = AgentStepRecord(step_index=len(self.step_records) + 1, **values)
        self.step_records.append(record)
        if self.metrics is not None:
            from nycti.agent_trace import project_step

            project_step(record, self.metrics)

    def elapsed_ms(self) -> int:
        return max(round((time.perf_counter() - self.started_at) * 1000), 0)
