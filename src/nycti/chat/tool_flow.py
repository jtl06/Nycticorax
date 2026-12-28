from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING
import time

from nycti.chat.tool_plan import ToolBatch, plan_tool_batch
from nycti.chat.tool_runner import ToolBatchTimeout, ToolRunner
from nycti.chat.evidence_enforcement import append_evidence_guidance
from nycti.chat.loop_messages import append_assistant_tool_call_message, append_skipped_tool_result, append_tool_outcomes
from nycti.chat.orchestrator_support import increment_metric
from nycti.chat.contracts import AgentStep, AnswerProfile, StopReason
from nycti.chat.run_state import AgentRun, CorrectionKind
from nycti.chat.tool_io import RequestScope, ToolOutcome, ToolStatus
from nycti.chat.tools.registry import Schedule, build_chat_tools, get_tool_spec, tool_schedule
from nycti.progress import ResponseProgressPhase, ResponseProgressReporter, advance_response_progress
from nycti.timing import elapsed_ms


if TYPE_CHECKING:
    from nycti.llm.types import LLMChatTurn


@dataclass(kw_only=True, slots=True)
class ToolSession:
    """One request's authorized tools, execution identity and receipt handling."""

    run: AgentRun
    runner: ToolRunner
    scope: RequestScope
    progress: ResponseProgressReporter | None
    names: set[str] = field(init=False)
    schemas: list[dict[str, object]] = field(init=False)
    _search_paused: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        assert self.run.answer_plan is not None
        self._set_names(set(self.run.answer_plan.eligible_tool_names))

    def _set_names(self, names: set[str]) -> None:
        self.names = names
        self.schemas = build_chat_tools(names)

    def _request_correction(self, reason: str) -> bool:
        if self.run.use_correction(CorrectionKind.DUPLICATE_TOOL):
            self.run.messages.append({"role": "user", "content": reason})
        else:
            self.run.stop_reason = StopReason.DUPLICATE_TOOL_CALL
        return False

    async def handle(self, turn: LLMChatTurn) -> bool:
        """True when the server receipts complete the response without another model turn."""
        run = self.run
        # An ambiguous protocol turn cannot be replayed or correlated to a write.
        ids = {call.id for call in turn.tool_calls if isinstance(call.id, str) and call.id.strip()}
        if len(ids) != len(turn.tool_calls):
            increment_metric(run.metrics, "invalid_tool_batch_count")
            return self._request_correction("No tools ran. Retry with a unique, non-empty call ID for each tool.")

        batch = plan_tool_batch(run, turn.tool_calls, self.names)
        if self._search_paused:
            # This batch was checked against the restricted schemas. Restore for later turns.
            self._set_names(self.names | {"web"})
            self._search_paused = False
        append_assistant_tool_call_message(run.messages, turn)
        for call, reason, metric in batch.rejected:
            append_skipped_tool_result(run, call, reason=reason)
            increment_metric(run.metrics, metric)
        for call, reason in batch.skipped:
            append_skipped_tool_result(run, call, reason=reason)
        if not batch.executable:
            if not batch.skipped:
                return self._request_correction(
                    "Those exact tool calls already ran. Use their existing results and answer, "
                    "or call a materially different tool request."
                )
            if not run.can_start_model_turn():
                run.stop_reason = StopReason.TOOL_CALL_BUDGET
                return False
            self._set_names(batch.remaining_names(self.names, run.remaining_tool_cost_units()))
            run.messages.append({"role": "user", "content": (
                "The requested tool cannot start within the remaining server budget. Use any cheaper tool still "
                "available for a concrete gap, or answer now from existing evidence."
            )})
            increment_metric(run.metrics, "tool_budget_answer_recovery_count")
            return False
        outcomes = await self._execute(batch)
        if self.scope.writes.uncertain:
            # Never invite a retry or let a model infer success for an ambiguous commit.
            run.stop_reason = run.stop_reason or StopReason.FINAL_TEXT
            run.final_status = "failed"
            run.final_failure_reason = "write_unverified"
            return True
        if run.stop_reason == StopReason.DEADLINE:
            return False
        if len(outcomes) == len(turn.tool_calls) and _complete_receipts(outcomes):
            run.stop_reason = StopReason.FINAL_TEXT
            run.final_status = "failed" if any(o.result.status == ToolStatus.ERROR for o in outcomes) else "success"
            return True
        if not run.remaining_tool_cost_units():
            run.stop_reason = StopReason.TOOL_CALL_BUDGET
        elif (len(outcomes) == len(turn.tool_calls) and run.answer_plan
              and run.answer_plan.profile != AnswerProfile.DEEP
              and all(o.call.name == "web" and o.result.status == ToolStatus.OK
                      and o.result.metrics.get("web_search_all_repeated") for o in outcomes)):
            # Don't force finalization: the model can still open a source or use a narrower tool.
            self._set_names(self.names - {"web"})
            self._search_paused = True
            increment_metric(run.metrics, "web_search_pause_count")
        return False

    async def _execute(self, batch: ToolBatch) -> list[ToolOutcome]:
        run = self.run
        calls = batch.executable
        if self.scope.updates and not all(
            (spec := get_tool_spec(c.name)) and spec.allows_steering(c.arguments) for c in calls
        ):
            # Seal before yielding control: a committed write or action card must never be superseded.
            self.scope.updates.closed = True
        batch.reserve(run)
        run.step = AgentStep.TOOLS
        symbols = {
            symbol for call in calls if call.name in {"quote", "market_report"}
            if (spec := get_tool_spec(call.name)) and (payload := spec.parse_arguments(call.arguments))
            for symbol in getattr(payload, "symbols", ())
        }
        await advance_response_progress(
            self.progress, ResponseProgressPhase.TOOLS, tool_names=[call.name for call in calls], symbol_count=len(symbols),
        )
        started_at = time.perf_counter()
        remaining = run.work_seconds_remaining()
        try:
            if remaining <= 0:
                raise TimeoutError
            scope = replace(self.scope, usage_records=run.usage_records, work_deadline=started_at + remaining)
            outcomes = await self.runner.run(calls, scope=scope, timeout_seconds=remaining)
        except TimeoutError as exc:
            outcomes = exc.completed if isinstance(exc, ToolBatchTimeout) else []
            run.stop_reason = StopReason.DEADLINE
        finally:
            increment_metric(run.metrics, "tool_execution_wall_ms", elapsed_ms(started_at))

        reconciled = batch.reconcile(outcomes)
        if len(outcomes) != len(reconciled):
            increment_metric(run.metrics, "invalid_tool_outcome_count", len(outcomes) - len(reconciled))
        batch.release_invalid_research(run, reconciled)
        append_tool_outcomes(run, reconciled)
        received = {outcome.call.id for outcome in reconciled}
        for call in calls:
            if call.id not in received:
                reason = ("Tool execution timed out before a result was available." if run.stop_reason == StopReason.DEADLINE
                          else "Tool execution returned no result for this call.")
                append_skipped_tool_result(run, call, reason=f"{reason} Continue from the other available context.")
                increment_metric(run.metrics, "missing_tool_outcome_count")
        append_evidence_guidance(run, metrics=run.metrics)
        return reconciled


def _complete_receipts(outcomes: Sequence[ToolOutcome]) -> bool:
    """A completed dependent report can also finish the settings edits it waited for."""
    report = any(o.result.terminal and tool_schedule(o.call.name) is Schedule.AFTER_SETTINGS for o in outcomes)
    return bool(outcomes) and all(
        (o.result.receipt or o.result.proposal is not None) and (
            o.result.terminal or (report and o.result.status == ToolStatus.OK and tool_schedule(o.call.name) is Schedule.SETTINGS)
        ) for o in outcomes
    )
