from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING
import time

from nycti.chat.tool_budget import ToolBudgetSelection, available_tools_after_budget_skip, select_tool_calls_for_run
from nycti.chat.tool_runner import ToolBatchTimeout, ToolRunner
from nycti.chat.evidence_enforcement import append_evidence_guidance, prepare_answer_for_delivery
from nycti.chat.loop_messages import append_assistant_tool_call_message, append_skipped_tool_result, append_tool_outcomes
from nycti.chat.orchestrator_support import increment_metric
from nycti.chat.run_state import AgentRun, AgentStep, CorrectionKind, RequestScope, StopReason, ToolOutcome, ToolStatus
from nycti.chat.tools.registry import Schedule, build_chat_tools, get_tool_spec, tool_schedule
from nycti.chat.tools.schemas import GET_CHANNEL_CONTEXT_TOOL_NAME
from nycti.llm.tool_calls import call_signature
from nycti.progress import ResponseProgressPhase, ResponseProgressReporter, advance_response_progress
from nycti.timing import elapsed_ms


if TYPE_CHECKING:
    from nycti.llm.types import LLMChatTurn
    from nycti.llm.tool_calls import LLMToolCall


@dataclass(kw_only=True, slots=True)
class ToolSession:
    """One request's authorized tools, execution identity and receipt handling."""

    run: AgentRun
    runner: ToolRunner
    scope: RequestScope
    progress: ResponseProgressReporter | None
    names: set[str] = field(init=False)
    schemas: list[dict[str, object]] = field(init=False)

    def __post_init__(self) -> None:
        assert self.run.answer_plan is not None
        self._set_names(set(self.run.answer_plan.eligible_tool_names))

    def _set_names(self, names: set[str]) -> None:
        self.names = names
        self.schemas = build_chat_tools(names)

    async def handle(self, turn: LLMChatTurn) -> str:
        run = self.run
        # Ambiguous IDs cannot safely correlate a write to a receipt. Do not replay that protocol turn.
        ids = {call.id for call in turn.tool_calls if isinstance(call.id, str) and call.id.strip()}
        if len(ids) != len(turn.tool_calls):
            increment_metric(run.metrics, "invalid_tool_batch_count")
            if run.use_correction(CorrectionKind.DUPLICATE_TOOL):
                run.messages.append({"role": "user", "content": (
                    "No tools ran. Retry with a unique, non-empty call ID for each tool."
                )})
            else:
                run.stop_reason = StopReason.DUPLICATE_TOOL_CALL
            return ""
        append_assistant_tool_call_message(run.messages, turn)
        fresh = select_fresh_tool_calls(run, turn.tool_calls, available_tool_names=self.names, metrics=run.metrics)
        if not fresh:
            if run.use_correction(CorrectionKind.DUPLICATE_TOOL):
                run.messages.append({"role": "user", "content": (
                    "Those exact tool calls already ran. Use their existing results and answer, "
                    "or call a materially different tool request."
                )})
            else:
                run.stop_reason = StopReason.DUPLICATE_TOOL_CALL
            return ""
        selection = select_tool_calls_for_run(fresh, run)
        for skipped, reason in selection.skipped:
            append_skipped_tool_result(run, skipped, reason=reason)
        if not selection.executable:
            if not run.can_start_model_turn():
                run.stop_reason = StopReason.TOOL_CALL_BUDGET
                return ""
            remaining = available_tools_after_budget_skip(
                self.names, selection, remaining_cost_units=run.remaining_tool_cost_units(),
            )
            self._set_names(remaining)
            run.messages.append({"role": "user", "content": (
                "The requested tool cannot start within the remaining server budget. Use any cheaper tool still "
                "available for a concrete gap, or answer now from existing evidence."
            )})
            increment_metric(run.metrics, "tool_budget_answer_recovery_count")
            return ""
        outcomes = await self._execute(selection)
        if self.scope.writes.uncertain:
            # Never invite a retry or let a model infer success for an ambiguous commit.
            run.stop_reason = run.stop_reason or StopReason.FINAL_TEXT
            run.final_status = "failed"
            run.final_failure_reason = "write_unverified"
            return prepare_answer_for_delivery(run, "", metrics=run.metrics)
        if outcomes is None:
            return ""
        if len(outcomes) == len(turn.tool_calls) and _complete_receipts(outcomes):
            run.stop_reason = StopReason.FINAL_TEXT
            run.final_status = "failed" if any(o.result.status == "error" for o in outcomes) else "success"
            increment_metric(run.metrics, "server_rendered_reply_count")
            return prepare_answer_for_delivery(run, "", metrics=run.metrics)
        if not run.remaining_tool_cost_units():
            run.stop_reason = StopReason.TOOL_CALL_BUDGET
        return ""

    async def _execute(self, selection: ToolBudgetSelection) -> list[ToolOutcome] | None:
        run = self.run
        calls = selection.executable
        selection.reserve(run)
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

        expected = {call.id: call for call in calls if call.id}
        counts = Counter(o.call.id for o in outcomes)
        matched: dict[str, ToolOutcome] = {}
        for outcome in outcomes:
            call = expected.get(outcome.call.id)
            if (call is None or counts[call.id] != 1 or outcome.call.name != call.name
                    or outcome.call.arguments != call.arguments):
                increment_metric(run.metrics, "invalid_tool_outcome_count")
                continue
            matched[outcome.call.id] = outcome
        reconciled = [matched[call_id] for call_id in expected if call_id in matched]
        selection.release_invalid_research(run, reconciled)
        append_tool_outcomes(run, reconciled)
        timed_out = run.stop_reason == StopReason.DEADLINE
        reason = ("Tool execution timed out before a result was available." if timed_out
                  else "Tool execution returned no result for this call.")
        _append_unresolved(run, calls, reconciled, reason)
        append_evidence_guidance(run, metrics=run.metrics)
        return None if timed_out else reconciled


def _complete_receipts(outcomes: Sequence[ToolOutcome]) -> bool:
    """A completed dependent report can also finish the settings edits it waited for."""
    report = any(o.result.terminal and tool_schedule(o.call.name) is Schedule.AFTER_SETTINGS for o in outcomes)
    return bool(outcomes) and all(
        o.result.direct_reply and (
            o.result.terminal or (report and o.result.status == ToolStatus.OK and tool_schedule(o.call.name) is Schedule.SETTINGS)
        ) for o in outcomes
    )


def _blocked_signatures(run: AgentRun) -> set[tuple[str, str]]:
    """Allow one model-requested retry for a transient read failure, never for an uncertain write."""
    blocked = set(run.tool_attempts)
    for outcome in run.outcomes:
        result = outcome.result
        if result.status != ToolStatus.ERROR or not result.retryable or result.metrics.get("invalid_tool_arguments_count"):
            continue
        spec = get_tool_spec(outcome.call.name)
        signature = call_signature(outcome.call)
        if spec and spec.read_only and not spec.once_per_run and run.tool_attempts[signature] == 1:
            blocked.discard(signature)
    return blocked


def select_fresh_tool_calls(
    run: AgentRun,
    tool_calls: Sequence[LLMToolCall],
    *,
    available_tool_names: Collection[str],
    metrics: dict[str, int | str] | None,
) -> list[LLMToolCall]:
    """One receipt for every rejected request, including duplicates within the same batch."""
    fresh: list[LLMToolCall] = []
    signatures = _blocked_signatures(run)
    attempted = run.attempted_tools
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
        append_skipped_tool_result(run, call, reason=reason)
        increment_metric(metrics, metric)
    return fresh


def _append_unresolved(
    run: AgentRun, calls: Sequence[LLMToolCall], outcomes: Sequence[ToolOutcome], reason: str,
) -> None:
    receipted = {outcome.call.id for outcome in outcomes}
    for call in calls:
        if call.id and call.id not in receipted:
            receipted.add(call.id)
            append_skipped_tool_result(run, call, reason=f"{reason} Continue from the other available context.")
            increment_metric(run.metrics, "missing_tool_outcome_count")
