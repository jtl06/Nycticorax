from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Coroutine
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from nycti.llm.payloads import parse_json_object_payload
from nycti.llm.tool_calls import LLMToolCall, argument_digest
from nycti.market_models import MarketReceipt

if TYPE_CHECKING:
    from nycti.chat.action_confirmation import ActionProposal
    from nycti.chat.evidence import EvidenceLedger
    from nycti.llm.types import LLMUsage


def argument_field_names(tool_name: str, arguments: str) -> tuple[str, ...]:
    """Only schema keys are safe: an unrecognized JSON key can itself contain user data."""
    from nycti.chat.tools.registry import get_tool_spec

    spec = get_tool_spec(tool_name)
    if spec is None:
        return ()
    payload = parse_json_object_payload(arguments, strict=True)
    if payload is None:
        return ()
    return tuple(sorted(arg.name for arg in spec.inputs.arguments() if arg.name in payload)[:12])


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
    reports: tuple[MarketReceipt, ...] = ()
    successful_tools: frozenset[str] = frozenset()
    correction_context: bool = False
    run_id: str | None = None
    corrections: int = 0
    procedure_ids: tuple[int, ...] = ()


@dataclass(slots=True)
class ToolExecutionResult:
    content: str
    status: ToolStatus
    metrics: dict[str, int | str] = field(default_factory=dict)
    provenance: tuple[str, ...] = ()
    retryable: bool = False
    direct_reply: str = ""
    terminal: bool = False
    report: MarketReceipt | None = None
    feedback_logged: bool = False
    proposal: ActionProposal | None = None
    fallback_reply: str = ""  # Optional user-facing copy; content is for the model only.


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


@dataclass(slots=True, repr=False)
class WriteReceipts:
    """Shared only with the caller of this request, including when delivery is interrupted."""
    latest: ToolExecutionResult | None = None

    @property
    def uncertain(self) -> bool:
        return self.latest is not None and self.latest.status == ToolStatus.ERROR

    async def commit(
        self, operation: Coroutine[Any, Any, None], receipt: ToolExecutionResult, *, unverified: str,
    ) -> None:
        # A database worker may already be committing when /cancel arrives. Only
        # settle the in-flight commit; never shield a new edit or the whole batch.
        self.latest = ToolExecutionResult(unverified, ToolStatus.ERROR, direct_reply=unverified, terminal=True)
        task = asyncio.create_task(operation)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(task, timeout=1.0)
            except Exception:
                pass  # Keep the conservative receipt if completion is ambiguous.
            else:
                self.latest = receipt
            raise
        self.latest = receipt

    def interrupted(self, notice: str) -> str:
        return f"{notice}\n{self.latest.direct_reply}" if self.latest else notice


@dataclass(frozen=True, slots=True, repr=False)
class IsolatedUserData:
    """Use only the supplied user data; never fill missing fields from persistent storage."""

    watchlist: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class RequestScope:
    """Trusted caller identity, separate from model arguments and permissions."""

    user_id: int
    guild_id: int | None = None
    channel_id: int | None = None
    source_message_id: int | None = None
    isolated: IsolatedUserData | None = None
    as_of: datetime | None = None  # Trusted replay time; live tools use their actual observation time.
    writes: WriteReceipts = field(default_factory=WriteReceipts, repr=False, compare=False)
    # Nested calls must be accounted even if the outer tool is cancelled before returning a receipt.
    usage_records: list[LLMUsage] = field(default_factory=list, repr=False, compare=False)
    work_deadline: float | None = field(default=None, repr=False, compare=False)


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


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    """Bind a handler's complete return value to the exact call that produced it."""
    call: LLMToolCall
    result: ToolExecutionResult
    latency_ms: int = 0

    def model_content(self) -> str:
        return self.result.content.strip() or f"{self.call.name} returned no usable result."


@dataclass(slots=True)
class AgentRun:
    messages: list[dict[str, object]]
    request_text: str = ""
    budget: AgentBudget = field(default_factory=AgentBudget)
    answer_plan: AnswerPlan | None = None
    evidence_mode: EvidenceMode = EvidenceMode.INTERNAL
    metrics: dict[str, int | str] | None = field(default=None, repr=False, kw_only=True)
    run_id: str = field(default_factory=lambda: uuid4().hex)
    started_at: float = field(default_factory=time.perf_counter)
    step: AgentStep = AgentStep.MODEL
    stop_reason: StopReason | None = None
    model_turns: int = 0
    tool_cost_units: int = 0
    deep_research_calls: int = 0
    correction_kinds: set[CorrectionKind] = field(default_factory=set)
    continuations: int = 0
    tool_attempts: Counter[tuple[str, str]] = field(default_factory=Counter)
    evidence_guidance_message: dict[str, object] | None = field(default=None, repr=False)
    outcomes: list[ToolOutcome] = field(default_factory=list)
    step_records: list[AgentStepRecord] = field(default_factory=list)
    usage_records: list[LLMUsage] = field(default_factory=list)
    final_status: str = "running"
    final_failure_reason: str = ""

    _duration_ms: int | None = field(default=None, init=False, repr=False)
    _ledger: tuple[tuple[ToolOutcome, ...], EvidenceLedger] | None = field(default=None, init=False, repr=False)

    @property
    def corrections(self) -> int:
        return len(self.correction_kinds)

    @property
    def tool_calls(self) -> int:
        return self.tool_attempts.total()

    @property
    def attempted_tools(self) -> set[str]:
        return {name for name, _ in self.tool_attempts}

    @property
    def successful_tools(self) -> set[str]:
        return {o.call.name for o in self.outcomes if o.result.status == ToolStatus.OK}

    def summary(self) -> dict[str, str | int]:
        """Stable counters for the live reply, diagnostics and database writer."""
        return {
            "run_id": self.run_id, "final_status": self.final_status,
            "stop_reason": str(self.stop_reason or StopReason.FINAL_TEXT), "latency_ms": self.elapsed_ms(),
            "model_turn_count": self.model_turns, "tool_call_count": self.tool_calls,
            "correction_count": self.corrections, "continuation_count": self.continuations,
        }

    def finish(self, text: str) -> AgentReply:
        """Freeze the user-facing result before any optional telemetry is queued."""
        from nycti.agent_trace import project_completion, steps_json
        from nycti.market_receipts import MAX_RECEIPTS, RECEIPTS_KEY, serialize_receipts

        self._duration_ms = self.elapsed_ms()
        stop = self.stop_reason or StopReason.FINAL_TEXT
        reports = tuple(o.result.report for o in self.outcomes if o.result.report is not None)[-MAX_RECEIPTS:]
        details = project_completion(self, text)
        self.add_step_record(state=AgentStep.DONE, status="stopped", stop_reason=str(stop), details=details)
        if self.metrics is not None:
            self.metrics["_diagnostic_agent_steps_json"] = steps_json(self.step_records)
            if reports:
                self.metrics[RECEIPTS_KEY] = serialize_receipts(reports)
        return AgentReply(
            text=text, metrics=self.metrics, status=self.final_status, stop_reason=stop,
            run_id=self.run_id, corrections=self.corrections,
            usage=tuple(self.usage_records), steps=tuple(self.step_records), sources=self.evidence.public_sources,
            successful_tools=frozenset(self.successful_tools), reports=reports,
            correction_context=any(o.result.feedback_logged for o in self.outcomes),
        )

    def record_outcome(self, outcome: ToolOutcome, *, model_chars: int | None = None) -> None:
        if self.metrics is not None:
            from nycti.agent_trace import project_tool_metrics

            project_tool_metrics(self.metrics, outcome, model_chars)
        self.outcomes.append(outcome)
        self.add_step_record(
            state=AgentStep.TOOLS,
            tool_name=outcome.call.name,
            argument_hash=argument_digest(outcome.call.arguments),
            status=str(outcome.result.status),
            latency_ms=outcome.latency_ms,
            details={
                "retryable": outcome.result.retryable,
                "provenance": list(outcome.result.provenance),
                "batch_index": self.model_turns,
                "argument_fields": list(argument_field_names(outcome.call.name, outcome.call.arguments)),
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
        self.correction_kinds.add(kind)
        return True

    def add_step_record(self, **values: Any) -> None:
        record = AgentStepRecord(step_index=len(self.step_records) + 1, **values)
        self.step_records.append(record)
        if self.metrics is not None:
            from nycti.agent_trace import project_step

            project_step(record, self.metrics)

    def elapsed_ms(self) -> int:
        if self._duration_ms is not None:
            return self._duration_ms
        return max(round((time.perf_counter() - self.started_at) * 1000), 0)
