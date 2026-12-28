from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
import time
from typing import TYPE_CHECKING

from nycti.chat.evidence_enforcement import (
    prepare_answer_for_delivery,
    request_answer_repair,
)
from nycti.chat.loop_messages import append_assistant_tool_call_message, build_assistant_turn_message
from nycti.chat.model_runner import call_agent_model
from nycti.chat.orchestrator_support import (
    join_continuation_parts, should_continue_answer,
    looks_like_tool_call_markup,
    collect_reasoning,
    increment_metric,
)
from nycti.chat.contracts import AgentBudget, AgentOutputBudget, AgentReply, AgentStep, StopReason
from nycti.chat.run_state import AgentRun, CorrectionKind
from nycti.chat.run_telemetry import AgentRunTelemetryWriter
from nycti.chat.tool_fallback import fallback_text, looks_like_raw_tool_dump
from nycti.chat.tool_flow import ToolSession
from nycti.chat.tools.schemas import PROFILE_UPDATE_TOOL_NAME
from nycti.chat.tool_runner import ToolRunner
from nycti.chat.execution_plan import Conversation, resolve_execution_plan
from nycti.progress import ResponseProgressPhase, ResponseProgressReporter, advance_response_progress
if TYPE_CHECKING:
    from nycti.config import Settings
    from nycti.llm.types import ChatModel, LLMChatTurn


@dataclass(kw_only=True, repr=False)
class ChatOrchestrator:
    settings: Settings
    llm_client: ChatModel
    tool_runner: ToolRunner
    telemetry_writer: AgentRunTelemetryWriter | None = None
    agent_budget: AgentBudget = field(default_factory=AgentBudget)
    foreground_factory: Callable[[], ChatModel] | None = None

    async def run(
        self, request: Conversation, *, metrics: dict[str, int | str] | None = None,
        tool_runner: ToolRunner | None = None, progress: ResponseProgressReporter | None = None,
    ) -> tuple[AgentReply, list[str]]:
        runner = tool_runner or self.tool_runner
        scope = request.scope
        plan = resolve_execution_plan(
            self.settings, request, default_budget=self.agent_budget,
            provider_name=getattr(getattr(self.llm_client, "provider_capabilities", None), "name", ""),
            available=runner.available_tool_names(scope),
        )
        foreground: ChatModel = self.llm_client
        if (self.foreground_factory is not None and scope.guild_id is not None
                and plan.model == self.settings.openai_chat_model and tool_runner is None):
            foreground = self.foreground_factory()
        run = AgentRun(
            messages=plan.initial_messages(request), metrics=metrics,
            budget=plan.answer.budget, answer_plan=plan.answer, evidence_mode=request.evidence_mode,
            started_at=request.request_started_at if request.request_started_at is not None else time.perf_counter(),
        )
        tools = ToolSession(run=run, runner=runner, scope=scope, progress=progress)
        if metrics is not None:
            plan.record(metrics, tools.schemas)
            metrics.update(
                agent_run_id=run.run_id,
                market_watchlist_symbols=", ".join(request.market_watchlist_symbols),
            )
        engine = TurnEngine(
            run=run, model=plan.model, client=foreground, budget=plan.output, tools=tools,
            progress=progress,
        )
        try:
            text = await engine.execute()
            if (PROFILE_UPDATE_TOOL_NAME in run.attempted_tools
                    and PROFILE_UPDATE_TOOL_NAME not in run.successful_tools):
                # A model's acknowledgement cannot stand in for a committed personal edit.
                edits = [o.result for o in run.outcomes if o.call.name == PROFILE_UPDATE_TOOL_NAME]
                if any(edit.receipt for edit in edits):
                    text = ""  # The server already supplied the refusal or uncertain write receipt.
                elif edits and all(edit.input_rejected for edit in edits):
                    text = edits[-1].fallback_reply or "Profile unchanged. I couldn't apply that edit."
                else:
                    text = "I couldn't verify the change. Check `/memory profile:true` privately."
                run.final_status = "failed"
                run.final_failure_reason = run.final_failure_reason or "profile_edit_unverified"
            return run.finish(text), engine.reasoning
        except asyncio.CancelledError:
            run.stop_reason = StopReason.CANCELLED
            run.final_status = "cancelled"
            raise
        except Exception as exc:
            run.stop_reason = StopReason.RUNTIME_ERROR
            run.final_status, run.final_failure_reason = "failed", type(exc).__name__
            raise
        finally:
            if self.telemetry_writer is not None:
                queued = self.telemetry_writer.submit(run.freeze(), scope=scope)
                if metrics is not None:
                    metrics["agent_telemetry_queued"] = int(queued)


class Turn(StrEnum):
    WORK = "chat_reply"
    RECOVER = "chat_reply_final"
    CONTINUE = "chat_reply_continuation"


# Protect slow but useful recoveries without giving a second outage the whole remaining window.
PROVIDER_RECOVERY_SECONDS = 15.0


_RECOVER = (
    "Stop using tools. Give the best concise final answer from the context and tool results already "
    "available. Prefer current dated provider evidence over prior model knowledge or older speculative "
    "sources. State uncertainty briefly when evidence is incomplete. Do not paste raw tool output. "
    "Return normal Discord prose, not JSON or a serialized answer object, unless the user requested JSON."
)


@dataclass(kw_only=True, slots=True, repr=False)
class TurnEngine:
    """One request owns all mutable execution state, including recovery and continuations."""

    run: AgentRun
    model: str
    client: ChatModel
    budget: AgentOutputBudget
    tools: ToolSession
    progress: ResponseProgressReporter | None
    reasoning: list[str] = field(default_factory=list, init=False)

    def _steer(self, *, close: bool = False) -> bool:
        updates = self.tools.scope.updates
        if updates is None:
            return False
        if close:
            updates.closed = True
        pending = updates.take()
        if not pending:
            return False
        run = self.run
        increment_metric(run.metrics, "request_update_count", len(pending))
        run.reply_from = len(run.outcomes)
        self.reasoning.clear()
        for text in pending:
            run.messages.append({"role": "user", "content": (
                "Update from the same requester while you were working. Adapt the pending answer; "
                "earlier reads are available but their charts won't be sent automatically.\n" + text
            )})
        return True

    async def execute(self) -> str:
        """Only work can loop. Recovery and continuation are bounded, tool-free exits."""
        run = self.run
        while run.stop_reason is None:
            if not run.can_start_model_turn():
                run.stop_reason = (StopReason.DEADLINE if run.work_seconds_remaining() <= 0
                                   else StopReason.MODEL_TURN_BUDGET)
                break
            if run.should_finalize_from_evidence():
                run.stop_reason = StopReason.FINAL_ANSWER_WINDOW
                break
            await advance_response_progress(self.progress, ResponseProgressPhase.MODEL)
            self._steer()
            tokens = self.budget.tool_followup_tokens if run.outcomes else self.budget.reply_tokens
            try:
                turn = await self._call(Turn.WORK, tokens, run.messages)
            except TimeoutError:
                run.stop_reason = StopReason.DEADLINE
                break
            except Exception:
                increment_metric(run.metrics, "agent_provider_error_count")
                run.stop_reason = StopReason.PROVIDER_ERROR
                break

            # Never dispatch a superseded draft, especially one that proposed a write.
            if self._steer():
                continue
            if turn.tool_calls:
                complete = await self.tools.handle(turn)
                if self._steer():
                    if complete:
                        run.stop_reason, run.final_status = None, "running"
                    continue
                if complete:
                    self._steer(close=True)
                    if not self.tools.scope.writes.uncertain:
                        increment_metric(run.metrics, "server_rendered_reply_count")
                    await advance_response_progress(self.progress, ResponseProgressPhase.COMPOSING)
                    return prepare_answer_for_delivery(run, "", metrics=run.metrics)
            elif unusable_answer(turn.text):
                self._correct_empty(turn)
            elif not request_answer_repair(run, turn, metrics=run.metrics):
                run.stop_reason = StopReason.FINAL_TEXT
                run.final_status = "success"
                self._steer(close=True)
                await advance_response_progress(self.progress, ResponseProgressPhase.COMPOSING)
                return await self._finish(turn, tokens)

        self._steer(close=True)
        return await self._recover()

    async def _call(self, phase: Turn, tokens: int, messages: list[dict[str, object]]) -> LLMChatTurn:
        run = self.run
        working = phase == Turn.WORK
        run.step = AgentStep.MODEL if working else AgentStep.FINALIZE
        remaining = run.work_seconds_remaining() if working else run.final_seconds_remaining()
        if phase == Turn.RECOVER and run.stop_reason == StopReason.PROVIDER_ERROR:
            remaining = min(remaining, PROVIDER_RECOVERY_SECONDS)
        if remaining <= 0:
            raise TimeoutError
        promoted = run.answer_plan and run.answer_plan.promoted_tool_names
        turn = await call_agent_model(
            llm_client=self.client, run=run, chat_model=self.model, feature=phase.value,
            max_tokens=tokens, tools=self.tools.schemas if working else None, timeout_seconds=remaining,
            temperature=0.7 if working and not run.outcomes and not promoted else 0.4,
            messages=messages,
        )
        self.reasoning.extend(collect_reasoning(turn))
        return turn

    async def _recover(self) -> str:
        run = self.run
        await advance_response_progress(self.progress, ResponseProgressPhase.COMPOSING)
        run.messages.append({"role": "user", "content": _RECOVER})
        if run.final_seconds_remaining() <= 0:
            return self._failure("no_time_remaining")
        try:
            turn = await self._call(Turn.RECOVER, self.budget.final_tokens, run.messages)
        except TimeoutError:
            return self._failure("timeout")
        except Exception as exc:
            return self._failure("provider_error", _summarize_exception(exc))
        defect = unusable_answer(turn.text)
        if defect == "empty":
            increment_metric(run.metrics, "chat_empty_final_count")
            return self._failure("empty")
        if defect:
            return self._failure("raw_output", defect)
        run.final_status = "recovered"
        return await self._finish(turn, self.budget.final_tokens)

    async def _finish(self, turn: LLMChatTurn, tokens: int) -> str:
        run = self.run
        draft = turn.text
        if (run.continuations < run.budget.max_continuations and run.final_seconds_remaining() > 0
                and should_continue_answer(turn, max_tokens=tokens)):
            run.continuations += 1
            increment_metric(run.metrics, "chat_length_finish_count")
            messages: list[dict[str, object]] = [
                *run.messages, build_assistant_turn_message(turn),
                {"role": "user", "content": "Continue exactly where the answer stopped. Do not restart or repeat earlier content."},
            ]
            try:
                extra = await self._call(Turn.CONTINUE, self.budget.continuation_tokens, messages)
            except TimeoutError:
                pass  # The optional continuation never costs the caller a usable draft.
            except Exception:
                increment_metric(run.metrics, "chat_continuation_failure_count")
            else:
                increment_metric(run.metrics, "chat_continuation_count")
                if not unusable_answer(extra.text):
                    draft = join_continuation_parts([draft, extra.text])
        return prepare_answer_for_delivery(run, draft, metrics=run.metrics)

    def _correct_empty(self, turn: LLMChatTurn) -> None:
        run = self.run
        increment_metric(run.metrics, "chat_empty_turn_count")
        if run.metrics is not None:
            run.metrics["chat_empty_turn_feature"] = "chat_reply"
        if not run.use_correction(CorrectionKind.EMPTY_TURN):
            run.stop_reason = StopReason.EMPTY_TURN
            return
        if turn.text or turn.response_output_items:
            append_assistant_tool_call_message(run.messages, turn)
        run.messages.append({"role": "user", "content": (
            "Return either a native tool call or a concise final answer. "
            "Do not return raw tool output or textual tool-call markup."
        )})

    def _failure(self, reason: str, detail: str = "") -> str:
        run = self.run
        run.final_status, run.final_failure_reason = "fallback", detail or reason
        increment_metric(run.metrics, "chat_final_failure_count")
        if run.metrics is not None:
            run.metrics["chat_final_failure_reason"] = reason
            if detail:
                key = "chat_final_raw_output_kind" if reason == "raw_output" else "chat_final_failure_error"
                run.metrics[key] = detail
        return prepare_answer_for_delivery(run, fallback_text(run), metrics=run.metrics)


def unusable_answer(text: str) -> str:
    if not text:
        return "empty"
    if looks_like_raw_tool_dump(text):
        return "tool_dump"
    if looks_like_tool_call_markup(text):
        return "tool_call_markup"
    return ""


def _summarize_exception(exc: Exception) -> str:
    text = " ".join(str(exc).split())
    if len(text) > 160:
        text = text[:157].rstrip() + "..."
    return f"{type(exc).__name__}: {text}"
