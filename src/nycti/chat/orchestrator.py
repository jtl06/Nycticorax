from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
import time
from typing import TYPE_CHECKING

from nycti.chat.evidence_enforcement import (
    prepare_answer_for_delivery,
    request_answer_repair,
)
from nycti.chat.loop_messages import build_assistant_turn_message, fallback_text
from nycti.chat.loop_messages import (
    append_assistant_tool_call_message,
    append_skipped_tool_result,
)
from nycti.chat.model_runner import call_agent_model
from nycti.chat.orchestrator_support import (
    agent_output_budget, record_output_budget_metrics,
    join_continuation_parts, should_continue_answer,
    looks_like_raw_tool_dump, looks_like_tool_call_markup,
    answer_model_for_profile,
    collect_reasoning,
    configured_hidden_reasoning_effort,
    constrain_answer_plan_to_runtime,
    format_available_tool_guidance,
    format_tool_schemas,
    increment_metric,
    quote_verification_prompt_for_price_answer,
)
from nycti.chat.run_state import (
    AgentBudget, AgentOutputBudget,
    AgentReply,
    AgentRun,
    AgentStep,
    AnswerProfile,
    CorrectionKind, EvidenceMode,
    StopReason,
)
from nycti.chat.run_telemetry import AgentRunTelemetryWriter, complete_agent_run
from nycti.chat.tool_budget import available_tools_after_budget_skip, select_tool_calls_for_run
from nycti.chat.tool_flow import execute_tool_batch, select_fresh_tool_calls
from nycti.chat.tool_runner import ToolRunner
from nycti.chat.tool_eligibility import select_answer_plan
from nycti.chat.tools.schemas import build_chat_tools
from nycti.progress import ResponseProgressPhase, ResponseProgressReporter, advance_response_progress
if TYPE_CHECKING:
    from nycti.config import Settings
    from nycti.llm.client import OpenAIClient, LLMChatTurn


@dataclass(kw_only=True, repr=False)
class ChatOrchestrator:
    settings: Settings
    llm_client: OpenAIClient
    tool_runner: ToolRunner
    telemetry_writer: AgentRunTelemetryWriter | None = None
    agent_budget: AgentBudget = field(default_factory=AgentBudget)

    async def run_chat_with_tools(
        self,
        *,
        chat_model: str,
        messages: list[dict[str, object]],
        guild_id: int | None,
        channel_id: int | None,
        user_id: int,
        source_message_id: int | None,
        request_text: str,
        metrics: dict[str, int | str] | None,
        request_context_text: str = "",
        market_watchlist_symbols: tuple[str, ...] = (),
        required_quote_symbols: tuple[str, ...] = (),
        tool_runner: ToolRunner | None = None,
        depth_override: AnswerProfile | str | None = None,
        request_started_at: float | None = None, evidence_mode: EvidenceMode = EvidenceMode.INTERNAL,
        progress: ResponseProgressReporter | None = None,
        tool_allowlist: frozenset[str] | None = None,
    ) -> tuple[AgentReply, list[str]]:
        answer_plan, permissions = select_answer_plan(
            request_text=request_text,
            context_text=request_context_text,
            guild_id=guild_id,
            default_budget=self.agent_budget,
            depth_override=depth_override,
        )
        active_tool_runner = tool_runner or self.tool_runner
        answer_plan = constrain_answer_plan_to_runtime(
            answer_plan, active_tool_runner,
            guild_id=guild_id, channel_id=channel_id, source_message_id=source_message_id,
        )
        if tool_allowlist is not None:
            answer_plan = replace(
                answer_plan, eligible_tool_names=answer_plan.eligible_tool_names & tool_allowlist,
                promoted_tool_names=tuple(n for n in answer_plan.promoted_tool_names if n in tool_allowlist),
            )
        chat_model = answer_model_for_profile(self.settings, answer_plan.profile, chat_model)
        tools = build_chat_tools(answer_plan.eligible_tool_names, promoted_tool_names=answer_plan.promoted_tool_names)
        available_tool_names = set(answer_plan.eligible_tool_names)
        foreground = self.llm_client
        if (getattr(foreground, "claude_budget", None) is not None and guild_id is not None
                and chat_model == self.settings.openai_chat_model and tool_runner is None):
            from nycti.llm.claude_chat import ClaudeChat
            foreground = ClaudeChat(foreground)
        run = AgentRun(
            messages=list(messages), metrics=metrics,
            request_text=request_text,
            budget=answer_plan.budget,
            permissions=permissions,
            answer_plan=answer_plan, evidence_mode=evidence_mode,
            started_at=request_started_at if request_started_at is not None else time.perf_counter(),
        )
        hidden_reasoning_effort = configured_hidden_reasoning_effort(
            self.settings, llm_client=self.llm_client,
            chat_model=chat_model, answer_plan=answer_plan)
        output_budget = agent_output_budget(
            self.settings, answer_profile=answer_plan.profile,
            hidden_reasoning_effort=hidden_reasoning_effort,
        )
        record_output_budget_metrics(metrics, output_budget)
        if available_tool_names:
            tool_guidance = format_available_tool_guidance(
                available_tool_names=available_tool_names, answer_profile=answer_plan.profile,
                promoted_tool_names=answer_plan.promoted_tool_names,
                market_watchlist_symbols=market_watchlist_symbols,
                required_quote_symbols=required_quote_symbols,
            )
            run.messages.append({"role": "user", "content": tool_guidance})
        if metrics is not None:
            metrics["_diagnostic_tool_schemas_json"] = format_tool_schemas(tools)
            metrics["chat_model"] = chat_model
            metrics["agent_run_id"] = run.run_id
            metrics["answer_profile"] = str(answer_plan.profile)
            metrics["answer_profile_reason"] = answer_plan.selection_reason
            metrics["answer_profile_explicit"] = "yes" if answer_plan.explicit_override else "no"
            metrics["answer_reasoning_effort_override"] = (
                answer_plan.reasoning_effort_override or "configured-default"
            )
            metrics["answer_timeout_seconds"] = str(answer_plan.budget.total_timeout_seconds)
            metrics.setdefault("tool_call_count", 0)
            metrics["exposed_tool_count"] = len(available_tool_names)
            metrics["exposed_tools"] = ", ".join(sorted(available_tool_names)) or "(none)"
            metrics["market_watchlist_symbols"] = ", ".join(market_watchlist_symbols)
            metrics["required_quote_symbols"] = ", ".join(required_quote_symbols)
        engine = TurnEngine(
            run=run, model=chat_model, client=foreground, budget=output_budget, runner=active_tool_runner,
            tools=tools, names=available_tool_names, progress=progress, guild_id=guild_id, channel_id=channel_id,
            user_id=user_id, source_message_id=source_message_id, context=request_context_text,
            watchlist=market_watchlist_symbols, required=required_quote_symbols,
        )
        text = await engine.execute()
        return await complete_agent_run(
            writer=self.telemetry_writer, run=run, text=text, reasoning=engine.reasoning,
            guild_id=guild_id, channel_id=channel_id, user_id=user_id,
        )


class Turn(StrEnum):
    WORK = "chat_reply"
    RECOVER = "chat_reply_final"
    CONTINUE = "chat_reply_continuation"


_RECOVER = (
    "Stop using tools. Give the best concise final answer from the context and tool results already "
    "available. Prefer current dated provider evidence over prior model knowledge or older speculative "
    "sources. State uncertainty briefly when evidence is incomplete. Do not paste raw tool output. "
    "Return normal Discord prose, not JSON or a serialized answer object, unless the user requested JSON."
)


@dataclass(kw_only=True, slots=True, repr=False)
class TurnEngine:
    """One request owns all mutable execution state, including its shrinking tool set."""

    run: AgentRun
    model: str
    client: OpenAIClient
    budget: AgentOutputBudget
    runner: ToolRunner
    tools: list[dict[str, object]]
    names: set[str]
    progress: ResponseProgressReporter | None
    guild_id: int | None
    channel_id: int | None
    user_id: int
    source_message_id: int | None
    context: str
    watchlist: tuple[str, ...]
    required: tuple[str, ...]
    reasoning: list[str] = field(default_factory=list, init=False)

    async def execute(self) -> str:
        run = self.run
        draft = ""
        messages = run.messages
        while True:
            if not draft and run.stop_reason is None:
                if not run.can_start_model_turn():
                    run.stop_reason = (StopReason.DEADLINE if run.work_seconds_remaining() <= 0
                                       else StopReason.MODEL_TURN_BUDGET)
                elif run.should_finalize_from_evidence():
                    run.stop_reason = StopReason.FINAL_ANSWER_WINDOW
            if draft:
                phase, tokens = Turn.CONTINUE, self.budget.continuation_tokens
            elif run.stop_reason is not None:
                phase, tokens = Turn.RECOVER, self.budget.final_tokens
                await advance_response_progress(self.progress, ResponseProgressPhase.COMPOSING)
                run.messages.append({"role": "user", "content": _RECOVER})
            else:
                phase = Turn.WORK
                tokens = self.budget.tool_followup_tokens if run.outcomes else self.budget.reply_tokens
                await advance_response_progress(self.progress, ResponseProgressPhase.MODEL)

            working = phase == Turn.WORK
            run.step = AgentStep.MODEL if working else AgentStep.FINALIZE
            remaining = run.work_seconds_remaining() if working else run.final_seconds_remaining()
            if remaining <= 0:
                if working:
                    run.stop_reason = StopReason.DEADLINE
                    continue
                return self._deliver(draft or self._failure("no_time_remaining"))
            try:
                turn = await call_agent_model(
                    llm_client=self.client, run=run, chat_model=self.model, feature=phase.value,
                    max_tokens=tokens, tools=self.tools if working else None, timeout_seconds=remaining,
                    temperature=0.7 if working and not run.outcomes and not run.answer_plan.promoted_tool_names else 0.4,
                    messages=messages,
                )
            except Exception as exc:
                timeout = isinstance(exc, TimeoutError)
                if working:
                    if not timeout:
                        increment_metric(run.metrics, "agent_provider_error_count")
                    run.stop_reason = StopReason.DEADLINE if timeout else StopReason.PROVIDER_ERROR
                    continue
                if draft:
                    if not timeout:
                        increment_metric(run.metrics, "chat_continuation_failure_count")
                    return self._deliver(draft)
                reason = "timeout" if timeout else "provider_error"
                return self._deliver(self._failure(reason, "" if timeout else _summarize_exception(exc)))

            self.reasoning.extend(collect_reasoning(turn))
            if working and turn.tool_calls:
                direct = await self._tools(turn)
                if direct:
                    await advance_response_progress(self.progress, ResponseProgressPhase.COMPOSING)
                    return direct
                continue

            defect = unusable_answer(turn.text)
            if draft:
                increment_metric(run.metrics, "chat_continuation_count")
                return self._deliver(draft if defect else join_continuation_parts([draft, turn.text]))
            if working:
                if defect:
                    self._correct_empty(turn)
                    continue
                if self._repair(turn):
                    continue
                run.stop_reason = StopReason.FINAL_TEXT
                run.final_status = "success"
                await advance_response_progress(self.progress, ResponseProgressPhase.COMPOSING)
            elif defect:
                if defect == "empty":
                    increment_metric(run.metrics, "chat_empty_final_count")
                    return self._deliver(self._failure("empty"))
                return self._deliver(self._failure("raw_output", defect, turn.text))
            else:
                run.final_status = "recovered"

            if (run.continuations >= run.budget.max_continuations or run.final_seconds_remaining() <= 0
                    or not should_continue_answer(turn, max_tokens=tokens)):
                return self._deliver(turn.text)
            # This optional request never replaces the canonical transcript or discards the draft.
            draft = turn.text
            run.continuations += 1
            increment_metric(run.metrics, "chat_length_finish_count")
            messages = [
                *run.messages, build_assistant_turn_message(turn),
                {"role": "user", "content": "Continue exactly where the answer stopped. Do not restart or repeat earlier content."},
            ]

    async def _tools(self, turn: LLMChatTurn) -> str:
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
            self.names = available_tools_after_budget_skip(
                self.names, selection, remaining_cost_units=run.remaining_tool_cost_units(),
            )
            self.tools = build_chat_tools(self.names, promoted_tool_names=run.answer_plan.promoted_tool_names)
            run.messages.append({"role": "user", "content": (
                "The requested tool cannot start within the remaining server budget. Use any cheaper tool still "
                "available for a concrete gap, or answer now from existing evidence."
            )})
            increment_metric(run.metrics, "tool_budget_answer_recovery_count")
            return ""
        outcomes = await execute_tool_batch(
            run=run, tool_runner=self.runner, budget_selection=selection, progress=self.progress,
            guild_id=self.guild_id, channel_id=self.channel_id, user_id=self.user_id,
            source_message_id=self.source_message_id,
        )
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

    def _repair(self, turn: LLMChatTurn) -> bool:
        run = self.run
        verification = quote_verification_prompt_for_price_answer(
            request_text=run.request_text, answer_text=turn.text, available_tool_names=self.names,
            used_tool_names=run.successful_tools, request_context_text=self.context,
            market_watchlist_symbols=self.watchlist,
        )
        return request_answer_repair(
            run, turn, metrics=run.metrics, request_text=run.request_text, required_quote_symbols=self.required,
            available_tool_names=self.names, quote_verification_prompt=verification,
        )

    def _correct_empty(self, turn: LLMChatTurn) -> None:
        run = self.run
        increment_metric(run.metrics, "chat_empty_turn_count")
        if run.metrics is not None:
            run.metrics["chat_empty_turn_feature"] = "chat_reply"
        if not run.use_correction(CorrectionKind.EMPTY_TURN):
            run.stop_reason = StopReason.EMPTY_TURN
            return
        if turn.text or getattr(turn, "response_output_items", []):
            append_assistant_tool_call_message(run.messages, turn)
        run.messages.append({"role": "user", "content": (
            "Return either a native tool call or a concise final answer. "
            "Do not return raw tool output or textual tool-call markup."
        )})

    def _deliver(self, answer: str) -> str:
        return prepare_answer_for_delivery(self.run, answer, metrics=self.run.metrics)

    def _failure(self, reason: str, detail: str = "", raw: str = "") -> str:
        run = self.run
        run.final_status, run.final_failure_reason = "fallback", detail or reason
        increment_metric(run.metrics, "chat_final_failure_count")
        if run.metrics is not None:
            run.metrics["chat_final_failure_reason"] = reason
            if detail:
                key = "chat_final_raw_output_kind" if reason == "raw_output" else "chat_final_failure_error"
                run.metrics[key] = detail
        return fallback_text(run, raw)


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
