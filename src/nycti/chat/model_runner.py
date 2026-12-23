from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from nycti.chat.orchestrator_support import append_raw_tool_trace
from nycti.llm.provider_policy import ProviderErrorKind, classify_provider_error
from nycti.timing import elapsed_ms

if TYPE_CHECKING:
    from nycti.chat.run_state import AgentRun
    from nycti.llm.types import ChatModel, LLMChatTurn, LLMProviderAttempt


async def call_agent_model(
    *,
    llm_client: ChatModel,
    run: AgentRun,
    chat_model: str,
    feature: str,
    max_tokens: int,
    temperature: float,
    tools: list[dict[str, object]] | None,
    timeout_seconds: float,
    messages: list[dict[str, object]],
) -> LLMChatTurn:
    started_at = time.perf_counter()
    plan = run.answer_plan
    effort = plan.reasoning_effort_override if plan else None
    provider = getattr(llm_client, "provider_capabilities", None)
    attempt_timeout = min(timeout_seconds, float(getattr(provider, "request_timeout_seconds", 30.0)))

    def record_attempts(attempts: list[LLMProviderAttempt]) -> None:
        for attempt in attempts:
            run.add_step_record(
                state=run.step, feature=f"{feature}_provider_attempt", requested_model=chat_model,
                active_model=attempt.model, provider=attempt.provider, attempt=attempt.attempt,
                status=attempt.status, latency_ms=attempt.latency_ms,
                details={
                    "native_tools": attempt.native_tools, "error": attempt.error[:240],
                    "request_ms": attempt.request_ms, "parse_ms": attempt.parse_ms,
                },
            )

    try:
        turn = await asyncio.wait_for(
            llm_client.complete_chat_turn(
                model=chat_model, feature=feature, max_tokens=max_tokens, temperature=temperature,
                messages=messages, tools=tools, use_native_tools=True, reasoning_effort_override=effort,
                request_timeout_seconds=attempt_timeout, request_max_retries=0,
            ),
            timeout=max(timeout_seconds, 0.001),
        )
    except (Exception, asyncio.CancelledError) as exc:
        turn_ms = elapsed_ms(started_at)
        cancelled = isinstance(exc, asyncio.CancelledError)
        error_kind = (
            ProviderErrorKind.TRANSIENT
            if isinstance(exc, (TimeoutError, asyncio.CancelledError))
            else classify_provider_error(exc)
        )
        record_attempts(getattr(exc, "nycti_provider_attempts", []))
        run.add_step_record(
            state=run.step, feature=feature, requested_model=chat_model, provider=getattr(provider, "name", ""),
            status="cancelled" if cancelled else "timeout" if isinstance(exc, TimeoutError) else "error",
            latency_ms=turn_ms,
            details={
                "error_kind": str(error_kind),
                "error": " ".join(str(exc).split())[:240],
            },
        )
        raise
    turn_ms = elapsed_ms(started_at)
    usage = turn.usage
    run.model_turns += 1
    run.usage_records.append(usage)
    record_attempts(turn.provider_attempts)
    if run.metrics is not None:
        append_raw_tool_trace(run.metrics, turn.raw_text)
    run.add_step_record(
        state=run.step, feature=feature, requested_model=chat_model, active_model=usage.model,
        provider=usage.provider, attempt=usage.attempt, status="ok", latency_ms=turn_ms,
        prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens, total_tokens=usage.total_tokens,
        details={
            "max_tokens": max_tokens, "tool_calls": len(turn.tool_calls), "finish_reason": turn.finish_reason,
            "native_tools": bool(tools), "cached_prompt_tokens": usage.cached_prompt_tokens,
            **({"cache_write_tokens": usage.cache_write_tokens,
                "cache_savings_micro_usd": usage.cache_savings_micro_usd}
               if usage.cache_savings_micro_usd is not None else {}),
            "reasoning_tokens": usage.reasoning_tokens, "refusal": bool(turn.refusal),
            "incomplete_details": turn.incomplete_details, "answer_profile": str(plan.profile) if plan else "",
            "reasoning_effort_override": effort,
        },
    )
    return turn
