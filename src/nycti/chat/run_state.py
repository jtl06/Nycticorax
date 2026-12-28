from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from nycti.agent_trace import RunRecord, argument_field_names, project_completion, project_step
from nycti.chat.contracts import AgentBudget, AgentReply, AgentStep, AgentStepRecord, AnswerPlan, EvidenceMode, StopReason
from nycti.chat.evidence import EvidenceLedger, build_evidence_ledger
from nycti.chat.tool_io import ToolOutcome, ToolStatus
from nycti.llm.tool_calls import argument_digest
from nycti.market_reports import MarketReceipt
from nycti.market_receipts import MAX_RECEIPTS
from nycti.chat.contracts import render_reply_text

if TYPE_CHECKING:
    from nycti.llm.types import LLMUsage


class CorrectionKind(StrEnum):
    DUPLICATE_TOOL = "duplicate_tool"
    EMPTY_TURN = "empty_turn"
    ANSWER_REPAIR = "answer_repair"


@dataclass(slots=True)
class AgentRun:
    messages: list[dict[str, object]]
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
    reply_from: int = 0  # Keep prior reads as evidence, not as output for a superseding request.
    step_records: list[AgentStepRecord] = field(default_factory=list)
    usage_records: list[LLMUsage] = field(default_factory=list)
    final_status: str = "running"
    final_failure_reason: str = ""

    _record: RunRecord | None = field(default=None, init=False, repr=False)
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

    def freeze(self, *, answer_text: str | None = None) -> RunRecord:
        """Snapshot completed work, including partial runs on cancellation and exceptional exits."""
        if self._record is not None:
            return self._record
        latency_ms = self.elapsed_ms()
        categories = tuple(sorted(map(str, self.correction_kinds)))
        stop = self.stop_reason or StopReason.FINAL_TEXT
        if answer_text is not None:
            from nycti.chat.routing_metrics import record_runtime_routing_metrics

            self.step = AgentStep.DONE
            self.add_step_record(
                state=self.step, status="stopped", stop_reason=str(stop),
                details={
                    "correction_categories": list(categories),
                    "tool_budget": {"cost_units": self.tool_cost_units, "deep_research_calls": self.deep_research_calls},
                    "routing": record_runtime_routing_metrics(
                        self.metrics, run=self, answer_text=answer_text, latency_ms=latency_ms,
                    ),
                },
            )
        return RunRecord(
            run_id=self.run_id, final_status=self.final_status, stop_reason=stop, latency_ms=latency_ms,
            model_turn_count=self.model_turns, tool_call_count=self.tool_calls, continuation_count=self.continuations,
            tool_cost_units=self.tool_cost_units, deep_research_calls=self.deep_research_calls,
            correction_categories=categories, failure_reason=self.final_failure_reason,
            steps=tuple(self.step_records), usage=tuple(self.usage_records),
        )

    def finish(self, text: str) -> AgentReply:
        # Only server-authored blocks can turn into attachments. Older reports remain as text.
        blocks: dict[str, str | MarketReceipt] = {}
        for outcome in self.outcomes[self.reply_from:]:
            if outcome.result.receipt:
                blocks.setdefault(outcome.result.direct_reply, outcome.result.receipt)
        retained = [key for key, value in blocks.items() if isinstance(value, MarketReceipt)]
        for key in retained[:-MAX_RECEIPTS]:
            blocks[key] = key
        receipts = tuple(blocks.values())
        record = self.freeze(answer_text=render_reply_text(text, receipts))
        reply = AgentReply(
            answer=text, metrics=self.metrics, status=record.final_status, stop_reason=record.stop_reason,
            run_id=record.run_id, corrections=record.correction_count, usage=record.usage, steps=record.steps,
            sources=self.evidence.public_sources, successful_tools=frozenset(self.successful_tools), receipts=receipts,
            correction_context=any(o.result.feedback_logged for o in self.outcomes),
        )
        if self.metrics is not None:
            project_completion(self.metrics, record, self.messages, self.outcomes, reply.reports)
        self._record = record
        return reply

    def record_outcome(self, outcome: ToolOutcome, *, model_chars: int | None = None) -> None:
        self.outcomes.append(outcome)
        self.add_step_record(
            state=AgentStep.TOOLS, outcome=outcome, model_chars=model_chars,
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

    def add_step_record(
        self, *, outcome: ToolOutcome | None = None, model_chars: int | None = None, **values: Any,
    ) -> None:
        record = AgentStepRecord(step_index=len(self.step_records) + 1, **values)
        self.step_records.append(record)
        if self.metrics is not None:
            project_step(record, self.metrics, outcome=outcome, model_chars=model_chars)

    def elapsed_ms(self) -> int:
        if self._record is not None:
            return self._record.latency_ms
        return max(round((time.perf_counter() - self.started_at) * 1000), 0)
