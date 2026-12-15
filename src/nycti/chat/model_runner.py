from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Protocol

from nycti.chat.orchestrator_support import append_raw_tool_trace
from nycti.llm.provider_policy import ProviderErrorKind, classify_provider_error
from nycti.timing import elapsed_ms

if TYPE_CHECKING:
    from nycti.chat.run_state import AgentRun
    from nycti.llm.types import LLMChatTurn


class ChatModel(Protocol):
    """One conversation's model, independent of transport and provider selection."""

    async def complete_chat_turn(
        self, *, model: str, feature: str, messages: list[dict[str, object]], max_tokens: int,
        temperature: float, tools: list[dict[str, object]] | None, use_native_tools: bool,
        reasoning_effort_override: str | None, request_timeout_seconds: float, request_max_retries: int,
    ) -> LLMChatTurn: ...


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
    reasoning_effort_override = _reasoning_effort_override(run)
    attempt_timeout = min(
        timeout_seconds,
        float(getattr(getattr(llm_client, "provider_capabilities", None), "request_timeout_seconds", 30.0)),
    )
    try:
        turn = await asyncio.wait_for(
            llm_client.complete_chat_turn(
                model=chat_model,
                feature=feature,
                max_tokens=max_tokens,
                temperature=temperature,
                messages=messages,
                tools=tools,
                use_native_tools=True,
                reasoning_effort_override=reasoning_effort_override,
                request_timeout_seconds=attempt_timeout,
                request_max_retries=0,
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
        _record_provider_attempts(
            run,
            feature=feature,
            requested_model=chat_model,
            attempts=getattr(exc, "nycti_provider_attempts", []),
        )
        run.add_step_record(
            state=run.step,
            feature=feature,
            requested_model=chat_model,
            provider=str(
                getattr(getattr(llm_client, "provider_capabilities", None), "name", "")
            ),
            status="cancelled" if cancelled else "timeout" if isinstance(exc, TimeoutError) else "error",
            latency_ms=turn_ms,
            details={
                "error_kind": str(error_kind),
                "error": " ".join(str(exc).split())[:240],
            },
        )
        raise
    run.model_turns += 1
    run.usage_records.append(turn.usage)
    turn_ms = elapsed_ms(started_at)
    _record_provider_attempts(
        run,
        feature=feature,
        requested_model=chat_model,
        attempts=getattr(turn, "provider_attempts", []),
    )
    cached = int(getattr(turn.usage, "cached_prompt_tokens", 0))
    reasoning = int(getattr(turn.usage, "reasoning_tokens", 0))
    if run.metrics is not None:
        append_raw_tool_trace(run.metrics, turn.raw_text)
    run.add_step_record(
        state=run.step,
        feature=feature,
        requested_model=chat_model,
        active_model=turn.usage.model,
        provider=str(getattr(turn.usage, "provider", "")),
        attempt=int(getattr(turn.usage, "attempt", 1)),
        status="ok",
        latency_ms=turn_ms,
        prompt_tokens=turn.usage.prompt_tokens,
        completion_tokens=turn.usage.completion_tokens,
        total_tokens=turn.usage.total_tokens,
        details={
            "max_tokens": max_tokens,
            "tool_calls": len(turn.tool_calls),
            "finish_reason": turn.finish_reason,
            "native_tools": bool(tools),
            "cached_prompt_tokens": cached,
            "reasoning_tokens": reasoning,
            "refusal": bool(getattr(turn, "refusal", "")),
            "incomplete_details": getattr(turn, "incomplete_details", {}),
            "answer_profile": (
                str(run.answer_plan.profile) if run.answer_plan is not None else ""
            ),
            "reasoning_effort_override": reasoning_effort_override,
        },
    )
    return turn


def _reasoning_effort_override(run: AgentRun) -> str | None:
    plan = run.answer_plan
    if plan is None:
        return None
    return plan.reasoning_effort_override


def _record_provider_attempts(
    run: AgentRun,
    *,
    feature: str,
    requested_model: str,
    attempts: object,
) -> None:
    if not isinstance(attempts, list):
        return
    for attempt in attempts:
        run.add_step_record(
            state=run.step,
            feature=f"{feature}_provider_attempt",
            requested_model=requested_model,
            active_model=str(getattr(attempt, "model", "")),
            provider=str(getattr(attempt, "provider", "")),
            attempt=int(getattr(attempt, "attempt", 0)),
            status=str(getattr(attempt, "status", "")),
            latency_ms=int(getattr(attempt, "latency_ms", 0)),
            details={
                "native_tools": bool(getattr(attempt, "native_tools", False)),
                "error": str(getattr(attempt, "error", ""))[:240],
                "request_ms": int(getattr(attempt, "request_ms", 0)),
                "parse_ms": int(getattr(attempt, "parse_ms", 0)),
            },
        )
