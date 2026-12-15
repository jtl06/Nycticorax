"""Reservation lifecycle around one metered chat turn: route, call, then settle/release/charge."""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TypedDict, Unpack

from nycti.llm.provider_policy import RELEASABLE_ERROR_KINDS, ProviderErrorKind, classify_provider_error
from nycti.llm.token_quota import DailyTokenQuota, TokenQuotaRoute
from nycti.llm.types import LLMChatTurn

LOGGER = logging.getLogger(__name__)


class TurnOptions(TypedDict):
    model: str
    feature: str
    messages: list[dict[str, object]]
    max_tokens: int
    temperature: float
    tools: list[dict[str, object]] | None
    use_native_tools: bool
    reasoning_effort_override: str | None
    request_timeout_seconds: float | None
    request_max_retries: int | None


async def complete_chat_turn_with_quota(
    *, quota: DailyTokenQuota | None, complete: Callable[..., Awaitable[LLMChatTurn]],
    **call_kwargs: Unpack[TurnOptions],
) -> LLMChatTurn:
    if quota is None:
        return await complete(**call_kwargs)
    model = call_kwargs["model"]
    route = await quota.route(model, messages=call_kwargs["messages"], tools=call_kwargs["tools"] or (),
                              max_tokens=call_kwargs["max_tokens"])
    call_kwargs["model"] = route.model
    if route.reasoning_effort is not None:
        call_kwargs["reasoning_effort_override"] = route.reasoning_effort
    if route.reservation_id is not None:
        # Hidden SDK retries can spend tokens more than once under one reservation.
        call_kwargs["request_max_retries"] = 0
    if route.fallback_reason:
        LOGGER.info("Daily token route switched feature=%s requested_model=%s active_model=%s reason=%s.",
                    call_kwargs["feature"], model, route.model, route.fallback_reason)
    try:
        turn = await complete(**call_kwargs)
    except BaseException as exc:
        if route.reservation_id is None:
            raise
        # Cancellation and other non-Exception exits are ambiguous: the provider may have run.
        kind = classify_provider_error(exc) if isinstance(exc, Exception) else ProviderErrorKind.TRANSIENT
        if kind != ProviderErrorKind.QUOTA_EXHAUSTED:
            await _finish_unused(quota, route, releasable=kind in RELEASABLE_ERROR_KINDS)
            raise
        await quota.mark_exhausted(route.model, route=route)
        fallback = quota.fallback_model
        if not fallback or fallback.casefold() == route.model.casefold():
            raise
        turn = await complete(**{**call_kwargs, "model": fallback, "request_max_retries": 0,
                                 "reasoning_effort_override": quota.fallback_reasoning_effort})
    else:
        if route.reservation_id is not None:
            usage = turn.usage
            if (str(usage.provider).casefold() == quota.provider.casefold()
                    and str(usage.model).casefold() == route.model.casefold()):
                await quota.settle(route, usage.total_tokens)
            else:
                # Another candidate or provider answered; judge only the reserved model's own failures.
                failures = [attempt for attempt in turn.provider_attempts
                            if attempt.model.casefold() == route.model.casefold() and attempt.status == "error"]
                await _finish_unused(quota, route, releasable=bool(failures) and all(
                    classify_provider_error(Exception(attempt.error)) in RELEASABLE_ERROR_KINDS
                    for attempt in failures
                ))
    turn.usage.requested_model = model
    return turn


async def _finish_unused(quota: DailyTokenQuota, route: TokenQuotaRoute, *, releasable: bool) -> None:
    await (quota.release(route) if releasable else quota.charge_uncertain(route))
