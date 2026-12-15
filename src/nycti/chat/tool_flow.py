from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
import time

from nycti.chat.tool_budget import ToolBudgetSelection, available_tools_after_budget_skip, select_tool_calls_for_run
from nycti.chat.tool_runner import ToolCallLike, ToolRunner
from nycti.chat.evidence_enforcement import append_evidence_guidance
from nycti.chat.loop_messages import append_assistant_tool_call_message, append_skipped_tool_result, append_tool_outcomes
from nycti.chat.orchestrator_support import increment_metric, tool_call_signature
from nycti.chat.run_state import AgentRun, AgentStep, CorrectionKind, StopReason, ToolOutcome
from nycti.chat.tools.parsing import parse_tool_symbol_list_arguments
from nycti.chat.tools.schemas import GET_CHANNEL_CONTEXT_TOOL_NAME, build_chat_tools
from nycti.progress import ResponseProgressPhase, ResponseProgressReporter, advance_response_progress
from nycti.timing import elapsed_ms


if TYPE_CHECKING:
    from nycti.llm.client import LLMChatTurn


@dataclass(kw_only=True, slots=True)
class ToolSession:
    """One request's authorized tools, execution identity and receipt handling."""

    run: AgentRun
    runner: ToolRunner
    guild_id: int | None
    channel_id: int | None
    user_id: int
    source_message_id: int | None
    progress: ResponseProgressReporter | None
    names: set[str] = field(init=False)
    schemas: list[dict[str, object]] = field(init=False)

    def __post_init__(self) -> None:
        assert self.run.answer_plan is not None
        self._set_names(set(self.run.answer_plan.eligible_tool_names))

    def _set_names(self, names: set[str]) -> None:
        plan = self.run.answer_plan
        assert plan is not None
        self.names = names
        self.schemas = build_chat_tools(names, promoted_tool_names=plan.promoted_tool_names)

    async def handle(self, turn: LLMChatTurn) -> str:
        run = self.run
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
        if outcomes is None:
            return ""
        if (outcomes and len(outcomes) == len(turn.tool_calls)
                and all(o.direct_reply and o.terminal for o in outcomes)):
            run.stop_reason = StopReason.FINAL_TEXT
            run.final_status = "failed" if any(o.status == "error" for o in outcomes) else "success"
            increment_metric(run.metrics, "server_rendered_reply_count")
            return "\n\n".join(dict.fromkeys(o.direct_reply for o in run.outcomes if o.direct_reply))
        if not run.remaining_tool_cost_units():
            run.stop_reason = StopReason.TOOL_CALL_BUDGET
        return ""

    async def _execute(self, selection: ToolBudgetSelection) -> list[ToolOutcome] | None:
        run = self.run
        calls = selection.executable
        record_executable_tool_calls(run, calls)
        run.step = AgentStep.TOOLS
        run.attempted_tools.update(call.name for call in calls)
        symbols = {
            symbol for call in calls if call.name in {"quote", "market_report"}
            for symbol in (parse_tool_symbol_list_arguments(call.arguments, max_items=40) or ())
        }
        await advance_response_progress(
            self.progress, ResponseProgressPhase.TOOLS, tool_names=[call.name for call in calls], symbol_count=len(symbols),
        )
        started_at = time.perf_counter()
        try:
            outcomes = await asyncio.wait_for(
                self.runner.run(
                    calls, guild_id=self.guild_id, channel_id=self.channel_id, user_id=self.user_id,
                    source_message_id=self.source_message_id, permissions=run.permissions,
                    run_id=run.run_id, step_index=run.model_turns,
                ),
                timeout=max(run.work_seconds_remaining(), 0.001),
            )
        except TimeoutError:
            selection.record_execution(run)
            _append_unresolved(run, calls, (), "Tool execution timed out before a result was available.")
            run.stop_reason = StopReason.DEADLINE
            return None
        finally:
            increment_metric(run.metrics, "tool_execution_wall_ms", elapsed_ms(started_at))

        expected = {call.id: call for call in calls if call.id}
        matched: dict[str, ToolOutcome] = {}
        for outcome in outcomes:
            call = expected.get(outcome.call_id)
            if call is None or outcome.call_id in matched or outcome.tool_name != call.name:
                increment_metric(run.metrics, "invalid_tool_outcome_count")
                continue
            matched[outcome.call_id] = outcome
        # The expected mapping retains first-call order, even for duplicate IDs.
        reconciled = [matched[call_id] for call_id in expected if call_id in matched]
        selection.record_execution(run, reconciled)
        append_tool_outcomes(run, reconciled)
        _append_unresolved(run, calls, reconciled, "Tool execution returned no result for this call.")
        append_evidence_guidance(run, metrics=run.metrics, request_text=run.request_text)
        return reconciled


def select_fresh_tool_calls(
    run: AgentRun,
    tool_calls: Sequence[ToolCallLike],
    *,
    available_tool_names: Collection[str],
    metrics: dict[str, int | str] | None,
) -> list[ToolCallLike]:
    """Reject unauthorized, already-executed and repeated channel-context calls with receipts."""
    fresh: list[ToolCallLike] = []
    batch_signatures: set[str] = set()
    for call in tool_calls:
        signature = tool_call_signature(call.name, call.arguments)
        if call.name not in available_tool_names:
            reason, metric = ("Rejected because this tool was not authorized for the current request.",
                              "unauthorized_tool_call_count")
        elif signature in run.seen_tool_signatures or signature in batch_signatures:
            reason, metric = "Skipped exact duplicate tool call; use the earlier result.", "duplicate_tool_call_count"
        elif call.name == GET_CHANNEL_CONTEXT_TOOL_NAME and (
            call.name in run.attempted_tools or any(prior.name == call.name for prior in fresh)
        ):
            reason, metric = (
                "Skipped because channel context is limited to one bounded read per response. "
                "Use the context already returned or ask one narrow clarification.",
                "repeated_channel_context_call_count",
            )
        else:
            batch_signatures.add(signature)
            fresh.append(call)
            continue
        append_skipped_tool_result(run, call, reason=reason)
        increment_metric(metrics, metric)
    return fresh


def record_executable_tool_calls(run: AgentRun, calls: Sequence[ToolCallLike]) -> None:
    run.seen_tool_signatures.update(tool_call_signature(call.name, call.arguments) for call in calls)


def _append_unresolved(
    run: AgentRun, calls: Sequence[ToolCallLike], outcomes: Sequence[ToolOutcome], reason: str,
) -> None:
    receipted = {outcome.call_id for outcome in outcomes}
    for call in calls:
        if call.id and call.id not in receipted:
            receipted.add(call.id)
            append_skipped_tool_result(run, call, reason=f"{reason} Continue from the other available context.")
            increment_metric(run.metrics, "missing_tool_outcome_count")
