"""First-party Messages API with isolated chat and background conversations."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import time
from typing import TYPE_CHECKING, Any, Unpack

import httpx

from nycti.llm.claude_budget import ClaudeProfile, ClaudeTokens, InvalidBilling
from nycti.llm.endpoint import ChatProvider
from nycti.llm.tool_calls import LLMToolCall
from nycti.llm.types import EmbeddingResult, LLMChatTurn, LLMProviderAttempt, LLMResult, ParsedTurn, TurnOptions
from nycti.prompts import get_system_prompt

if TYPE_CHECKING:
    from nycti.llm.claude_budget import ClaudeBudget
    from nycti.llm.client import OpenAIClient

LOGGER = logging.getLogger(__name__)
# Fresh input, output, five-minute write, read (nanodollars/token, including speed).
PROFILES = {
    "opus-5-6-medium": ClaudeProfile("claude-opus-5-6", "medium", "standard", 4000, 20000, 5000, 200),
    "opus-medium": ClaudeProfile("claude-opus-5-5", "medium", "standard", 4000, 20000, 5000, 200),
    "sonnet-5-6-medium": ClaudeProfile("claude-sonnet-5-6", "medium", "standard", 2000, 10000, 2500, 100),
    "sonnet-medium": ClaudeProfile("claude-sonnet-5-5", "medium", "standard", 2000, 10000, 2500, 100),
    "fable-low-fast": ClaudeProfile("claude-fable-5-2", "low", "fast", 16000, 80000, 20000, 400),
    "fable-low-standard": ClaudeProfile("claude-fable-5-2", "low", "standard", 8000, 40000, 10000, 200),
}
_REJECTED = (400, 401, 402, 403, 404, 413, 429)


def _prefix(payload: dict[str, Any], messages: list) -> bytes:
    """Include system and tool order when matching either source or rendered conversation."""
    return sha256(json.dumps((payload.get("system"), payload.get("tools"), messages),
                             ensure_ascii=False).encode()).digest()


class ClaudeChat(ChatProvider):
    """Claude under its own rolling dollar budget; any doubt hands the turn to the metered configured route."""

    def __init__(
        self, fallback: OpenAIClient, *, budget: ClaudeBudget, http: httpx.AsyncClient, profile: str | None = None,
    ) -> None:
        self.fallback = fallback
        self.budget = budget
        self.http = http
        self.profile = PROFILES[profile or fallback.settings.anthropic_chat_profile]
        self.model = self.profile.model
        self.disabled = False
        # Keep signed reasoning out of Discord, diagnostics and fallback requests.
        self.tool_turns: dict[str, tuple[bytes, list[dict[str, Any]]]] = {}
        self._continuation: tuple[int, bytes, str, list[dict[str, Any]]] | None = None

    def clear_history(self) -> None:
        self._continuation = None
        self.tool_turns.clear()

    async def _turn(self, **options: Unpack[TurnOptions]) -> LLMChatTurn:
        if not self.disabled and all(isinstance(m.get("content"), str) for m in options["messages"]):
            try:
                turn = await self._attempt(options)
                if turn is not None:
                    return turn
            except Exception as exc:
                LOGGER.warning("Claude unavailable (%s); using configured route.", type(exc).__name__)
        self.disabled = True
        return await self.fallback.complete_chat_turn(**options)

    def _payload(self, messages, tools, max_tokens):
        history: list[dict[str, Any]] = []
        payload = {"model": self.model, "messages": history, "max_tokens": max_tokens,
                   "output_config": {"effort": self.profile.effort}}
        system = [m["content"] for m in messages if m["role"] == "system"]
        # Anthropic prefixes include all preceding tools. Never let an automatic
        # breakpoint advance into a user's context, tool evidence or later instructions.
        if system and system[0] == get_system_prompt():
            payload["system"] = [{"type": "text", "text": system[0],
                                  "cache_control": {"type": "ephemeral", "ttl": "5m"}}]
            if len(system) > 1:
                payload["system"].append({"type": "text", "text": "\n\n".join(system[1:])})
        elif system:
            payload["system"] = "\n\n".join(system)
        if self.profile.speed == "fast":
            payload["speed"] = "fast"
        if tools:
            payload["tools"] = [{"name": f["name"], "description": f.get("description", ""),
                                 "input_schema": f["parameters"]} for f in (tool["function"] for tool in tools)]
        # A normal tool follow-up only appends. Reuse the previous wire prefix
        # locally without marking private content for Anthropic's shared cache.
        if self._continuation:
            n, key, call_id, prior = self._continuation
            calls = messages[n].get("tool_calls") if n < len(messages) else None
            if (calls and calls[0]["id"] == call_id and messages[n]["role"] == "assistant"
                    and key == _prefix(payload, messages[:n])):
                history.extend(prior)
                history.append({"role": "assistant", "content": list(self.tool_turns[call_id][1])})
                messages = messages[n + 1:]
        for message in messages:
            role, content = message["role"], message["content"]
            if role == "system":
                continue
            if role == "tool":
                role, blocks = "user", [{"type": "tool_result", "tool_use_id": message["tool_call_id"],
                                         "content": content}]
            elif message.get("tool_calls"):
                prefix, blocks = self.tool_turns[message["tool_calls"][0]["id"]]
                if prefix != _prefix(payload, history):
                    # A refreshed evidence ledger or changed tool set invalidates this signature.
                    # Keep text, tool_use IDs and their results intact, not the stale reasoning.
                    blocks = [b for b in blocks if b["type"] not in {"thinking", "redacted_thinking"}]
            else:
                blocks = [{"type": "text", "text": content}]
            if history and history[-1]["role"] == role:
                history[-1]["content"].extend(blocks)
            else:
                history.append({"role": role, "content": list(blocks)})
        return payload

    async def _attempt(self, kwargs):
        started = time.perf_counter()
        tools = kwargs["tools"] if kwargs["use_native_tools"] else None
        payload = self._payload(kwargs["messages"], tools, kwargs["max_tokens"])
        # Reserve for serialized text, tool framing and the full output budget.
        body = json.dumps(payload, ensure_ascii=False).encode()
        cacheable = isinstance(payload.get("system"), list)
        input_bound = len(body) + 2048
        hold = self.profile.reserve_cost(input_bound, payload["max_tokens"], cacheable=cacheable)
        ticket = await self.budget.reserve(hold)
        if ticket is None:
            LOGGER.info("Claude rolling budget unavailable; using configured route.")
            return None
        # Ambiguous failures and cancellation leave the full hold in place.
        response = await self.http.post(
            "https://api.anthropic.com/v1/messages", content=body,
            timeout=kwargs["request_timeout_seconds"] or 30,
            headers={"x-api-key": self.fallback.settings.anthropic_api_key,
                     "anthropic-version": "2023-06-01", "content-type": "application/json"},
        )
        if response.status_code in _REJECTED:
            await self.budget.settle(ticket, 0)
            LOGGER.warning("Claude rejected request (HTTP %s).", response.status_code)
            return None
        response.raise_for_status()
        data = response.json()
        usage = data.get("usage")
        if (not isinstance(usage, dict) or data.get("model", self.model) != self.model
                or usage.get("speed", self.profile.speed) != self.profile.speed
                or usage.get("service_tier", "standard") != "standard"
                or any((usage.get("server_tool_use") or {}).values())):
            raise InvalidBilling("Unexpected Claude route or usage")
        tokens = ClaudeTokens.parse(usage, cacheable=cacheable, input_bound=input_bound,
                                    output_bound=payload["max_tokens"])
        cost = self.profile.charge(*tokens)
        try:
            await self.budget.settle(ticket, cost)
        except Exception:
            LOGGER.warning("Claude settlement failed; keeping original reservation.")
            self.disabled = True
        blocks, reason = data["content"], data["stop_reason"]
        text = "\n".join(b["text"] for b in blocks if b["type"] == "text").strip()
        calls = [LLMToolCall(b["id"], b["name"], json.dumps(b["input"])) for b in blocks if b["type"] == "tool_use"]
        if reason == "refusal":
            calls, text = [], text or "I can't help with that request."
        if calls:
            if reason != "tool_use":
                return None
            history = payload["messages"]
            self.tool_turns[calls[0].id] = (_prefix(payload, history), blocks)
            source = kwargs["messages"]
            self._continuation = (len(source), _prefix(payload, source), calls[0].id, history)
        else:
            self._continuation = None
        attempt = LLMProviderAttempt(1, "anthropic", self.model, "ok", round((time.perf_counter() - started) * 1000),
                                     bool(tools))
        return ParsedTurn(
            text=text, tool_calls=calls, model=self.model, prompt_tokens=tokens.inputs, completion_tokens=tokens.output,
            total_tokens=tokens.inputs + tokens.output, refusal=text if reason == "refusal" else "",
            cached_prompt_tokens=tokens.read, cache_write_tokens=tokens.write,
            cache_savings_micro_usd=self.profile.charge(tokens.inputs, tokens.output) - cost if cacheable else None,
            finish_reason="tool_calls" if calls else "length" if reason == "max_tokens" else "stop",
        ).to_turn(feature=kwargs["feature"], provider="anthropic", requested_model=self.model,
                  attempts=[attempt], cost_usd=cost / 1_000_000)


@dataclass(frozen=True, slots=True, repr=False)
class ClaudeMemory:
    """Share the Claude pool and cap, never a conversation's state or failure flag."""

    fallback: OpenAIClient
    budget: ClaudeBudget
    http: httpx.AsyncClient

    async def complete_chat(self, **options: Any) -> LLMResult:
        chat = ClaudeChat(self.fallback, budget=self.budget, http=self.http,
                          profile=self.fallback.settings.anthropic_memory_profile)
        # The model supplied by the memory writer remains the configured overflow route.
        async with asyncio.timeout(options.get("request_timeout_seconds")):
            return await chat.complete_chat(**options)

    async def create_embedding(self, *, model: str, feature: str, text: str | list[str]) -> EmbeddingResult:
        return await self.fallback.create_embedding(model=model, feature=feature, text=text)
