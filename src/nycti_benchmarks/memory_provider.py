"""Three fixed text routes with no retries, model fallback, tools, or access to Nycti's database."""
from __future__ import annotations

import asyncio
import json
import os
from time import perf_counter
from typing import TextIO

import httpx

from nycti.llm.claude_budget import ClaudeTokens, InvalidBilling
from nycti.llm.responses_adapter import build_responses_request, parse_responses_turn
from nycti.llm.types import LLMResult, LLMUsage
from nycti_benchmarks.budget import BudgetStop

SOL, SONNET, LUNA = "gpt-6.1-sol", "claude-sonnet-5-6", "gpt-5.6-luna"
# Nanodollars per token: non-cached input, output, 30m write, cached input.
# The Sonnet route has no cache breakpoint. Full price, no credits assumed.
RATES = {SOL: (2000, 10000, 2500, 100), SONNET: (2000, 10000, 2500, 100), LUNA: (200, 1200, 250, 20)}


def _meter(model: str, data: dict, input_bound: int, limit: int) -> tuple[int, int, int, int]:
    usage = data["usage"]
    if model == SONNET:
        if (data["model"] != model or usage.get("speed", "standard") != "standard"
                or usage.get("service_tier", "standard") != "standard" or any((usage.get("server_tool_use") or {}).values())):
            raise InvalidBilling("Unexpected Anthropic route")
        return ClaudeTokens.parse(usage, cacheable=False, input_bound=input_bound, output_bound=limit)
    if (data["model"] != model and not data["model"].startswith(model + "-20")) or data.get("service_tier", "default") != "default":
        raise InvalidBilling("Unexpected OpenAI route")
    details = usage.get("input_tokens_details") or {}
    inputs, output = usage["input_tokens"], usage["output_tokens"]
    read, write = details.get("cached_tokens", 0), details.get("cache_write_tokens", 0)
    if (not all(type(n) is int and n >= 0 for n in (inputs, output, read, write))
            or not 0 < inputs <= input_bound or output > limit or read + write > inputs
            or (details.get("cache_write_tokens_details") or {}).get("ttl_12h_tokens")):
        raise InvalidBilling("OpenAI usage outside approved bounds")
    return inputs - read - write, output, write, read


class Spending:
    """Single serial run. Reserve durably before POST; an unverified call retains its full hold."""

    def __init__(self, log: TextIO, cap: int):
        self.log = log
        self.cap = cap
        self.held = self.settled = self.count = 0
        self._event(cap_micro_usd=cap, rates_nano=RATES)

    def _event(self, **event: object) -> None:
        try:
            self.log.write(json.dumps(event) + "\n")
            self.log.flush()
            os.fsync(self.log.fileno())
        except OSError as exc:
            raise BudgetStop("Unable to persist the experiment ledger") from exc

    def reserve(self, model: str, amount: int) -> int:
        if amount <= 0 or self.settled + self.held + amount > self.cap:
            raise BudgetStop("Next call would exceed the run cap.")
        self.count += 1
        self._event(call=self.count, model=model, reserve_micro_usd=amount)
        self.held += amount
        return self.count

    def settle(self, ticket: int, hold: int, cost: int) -> None:
        if not 0 < cost <= hold:
            raise BudgetStop("Unverified price; reservation retained.")
        self._event(call=ticket, cost_micro_usd=cost)
        self.held -= hold
        self.settled += cost


class MemoryModelClient:
    def __init__(self, http: httpx.AsyncClient, keys: dict[str, str], spend: Spending):
        self.http, self.keys, self.spend = http, keys, spend
        self.calls: list[dict] = []

    async def complete_chat(
        self, *, model: str, feature: str, messages: list[dict[str, object]], max_tokens: int, temperature: float,
        reasoning_effort_override: str | None = None, request_timeout_seconds: float | None = None,
        request_max_retries: int | None = None,
    ) -> LLMResult:
        if (model not in RATES or max_tokens != {"memory_extract": 560, "memory_consolidate": 480}.get(feature)
                or [m["role"] for m in messages] != ["system", "user"] or request_max_retries != 0
                or not all(isinstance(m["content"], str) for m in messages) or request_timeout_seconds != 8.0):
            raise BudgetStop("Only reviewed simulator memory requests are permitted.")
        payload: dict
        if model == SONNET:
            url = "https://api.anthropic.com/v1/messages"
            headers = {"x-api-key": self.keys["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"}
            payload = dict(model=model, system=messages[0]["content"], messages=messages[1:],
                           max_tokens=max_tokens, output_config={"effort": "medium"})
        else:
            url = "https://api.openai.com/v1/responses"
            headers = {"Authorization": "Bearer " + self.keys["OPENAI_API_KEY"]}
            payload = build_responses_request(model=model, messages=messages, max_tokens=max_tokens, temperature=temperature,
                                              tools=None, reasoning_effort="medium", service_tier="default")
            extra = payload.pop("extra_body")
            if not isinstance(extra, dict) or extra.get("prompt_cache_options") != {"mode": "implicit", "ttl": "30m"}:
                raise BudgetStop("Review changed cache settings before making paid requests.")
            payload.update(extra)
        body = json.dumps(payload, ensure_ascii=False).encode()
        bound = len(body) + 2048
        rates = RATES[model]
        if bound > 16000:
            raise BudgetStop("Unexpected input size.")
        # No Sonnet caching; even a full write at the pinned OpenAI 30m TTL must fit.
        input_ceiling = rates[0] if model == SONNET else rates[2]
        hold = (bound * input_ceiling + max_tokens * rates[1] + 999) // 1000
        ticket = self.spend.reserve(model, hold)
        call = dict(call=ticket, model=model, feature=feature, messages=messages, max_tokens=max_tokens, effort="medium")
        self.calls.append(call)
        started = perf_counter()
        try:
            async with asyncio.timeout(request_timeout_seconds):
                # httpx otherwise imposes its own five-second read limit inside the memory deadline.
                response = await self.http.post(url, content=body, timeout=request_timeout_seconds,
                                                headers={**headers, "Content-Type": "application/json"})
        except (TimeoutError, httpx.TimeoutException):
            call.update(error="timeout", text="")
            return LLMResult("", LLMUsage(feature, model, 0, 0, 0, 0))
        except httpx.HTTPError as exc:
            raise BudgetStop(f"{model}: {type(exc).__name__}; reservation retained.") from None
        finally:
            call["latency_ms"] = round((perf_counter() - started) * 1000)
        if response.status_code != 200:
            raise BudgetStop(f"{model}: HTTP {response.status_code}; reservation retained.")
        try:
            data = response.json()
            counts = _meter(model, data, bound, max_tokens)
            if model == SONNET:
                text = "\n".join(part["text"] for part in data["content"] if part["type"] == "text")
                finish = data["stop_reason"]
            else:
                parsed = parse_responses_turn(data, requested_model=model)
                text, finish = parsed.text, parsed.finish_reason
            cost = (sum(n * rate for n, rate in zip(counts, rates, strict=True)) + 999) // 1000
            call.update(text=text, finish=finish, returned_model=data["model"], usage=data["usage"], cost_micro_usd=cost)
        except (KeyError, TypeError, AttributeError, RuntimeError, ValueError) as exc:
            raise BudgetStop(f"{model}: unverified response ({type(exc).__name__}); reservation retained.") from None
        self.spend.settle(ticket, hold, cost)
        fresh, output, write, read = counts
        inputs = fresh + write + read
        usage = LLMUsage(feature, model, inputs, output, inputs + output, cost / 1_000_000,
                         provider="anthropic" if model == SONNET else "openai", requested_model=model,
                         cached_prompt_tokens=read, cache_write_tokens=write)
        return LLMResult(text, usage)
