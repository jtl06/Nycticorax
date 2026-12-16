from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from nycti.agent_trace import argument_field_names, project_completion, project_step, project_tool_metrics, steps_json
from nycti.chat.contracts import AgentBudget, AgentReply, AgentStep, AgentStepRecord, AnswerPlan, EvidenceMode, StopReason
from nycti.chat.evidence import EvidenceLedger, build_evidence_ledger
from nycti.chat.tool_io import ToolOutcome, ToolStatus
from nycti.llm.tool_calls import argument_digest
from nycti.market_receipts import MAX_RECEIPTS, RECEIPTS_KEY, serialize_receipts

if TYPE_CHECKING:
    from nycti.llm.types import LLMUsage


class CorrectionKind(StrEnum):
    DUPLICATE_TOOL = "duplicate_tool"
    EMPTY_TURN = "empty_turn"
    ANSWER_REPAIR = "answer_repair"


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
        self._duration_ms = self.elapsed_ms()
        stop = self.stop_reason or StopReason.FINAL_TEXT
        reports = tuple(o.result.report for o in self.outcomes if o.result.report is not None)[-MAX_RECEIPTS:]
        self.step = AgentStep.DONE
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
            project_step(record, self.metrics)

    def elapsed_ms(self) -> int:
        if self._duration_ms is not None:
            return self._duration_ms
        return max(round((time.perf_counter() - self.started_at) * 1000), 0)
