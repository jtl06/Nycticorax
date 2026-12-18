"""First-party Messages API route scoped to one foreground conversation."""
from __future__ import annotations

from hashlib import sha256
import json
import logging
import time
from typing import TYPE_CHECKING, Any, Unpack

import httpx

from nycti.llm.endpoint import ChatProvider
from nycti.llm.tool_calls import LLMToolCall
from nycti.llm.types import LLMChatTurn, LLMProviderAttempt, ParsedTurn, TurnOptions

if TYPE_CHECKING:
    from nycti.llm.claude_budget import ClaudeBudget
    from nycti.llm.client import OpenAIClient

LOGGER = logging.getLogger(__name__)
# Model, effort, speed, microdollars per input/output token. No hosted tools or cache writes.
PROFILES = {
    "opus-medium": ("claude-opus-5-5", "medium", "standard", 4, 20),
    "sonnet-medium": ("claude-sonnet-5-5", "medium", "standard", 2, 10),
    "fable-low-fast": ("claude-fable-5-2", "low", "fast", 16, 80),
    "fable-low-standard": ("claude-fable-5-2", "low", "standard", 8, 40),
}
_REJECTED = (400, 401, 402, 403, 404, 413, 429)


def _prefix(payload: dict[str, Any]) -> bytes:
    """Thinking signatures bind to the exact system, tools and preceding message blocks."""
    fields = (payload.get("system"), payload.get("tools"), payload["messages"])
    return sha256(json.dumps(fields, ensure_ascii=False).encode()).digest()


class ClaudeChat(ChatProvider):
    """Claude under its own rolling dollar budget; any doubt hands the turn to the metered configured route."""

    def __init__(self, fallback: OpenAIClient, *, budget: ClaudeBudget, http: httpx.AsyncClient) -> None:
        self.fallback = fallback
        self.budget = budget
        self.http = http
        self.model, self.effort, self.speed, self.input_rate, self.output_rate = PROFILES[
            fallback.settings.anthropic_chat_profile
        ]
        self.disabled = False
        # Keep signed reasoning out of Discord, diagnostics and fallback requests.
        self.tool_turns: dict[str, tuple[bytes, list[dict[str, Any]]]] = {}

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
                   "output_config": {"effort": self.effort}}
        system = [m["content"] for m in messages if m["role"] == "system"]
        if system:
            payload["system"] = "\n\n".join(system)
        if self.speed == "fast":
            payload["speed"] = "fast"
        if tools:
            payload["tools"] = [{"name": f["name"], "description": f.get("description", ""),
                                 "input_schema": f["parameters"]} for f in (tool["function"] for tool in tools)]
        for message in messages:
            role, content = message["role"], message["content"]
            if role == "system":
                continue
            if role == "tool":
                role, blocks = "user", [{"type": "tool_result", "tool_use_id": message["tool_call_id"],
                                         "content": content}]
            elif message.get("tool_calls"):
                prefix, blocks = self.tool_turns[message["tool_calls"][0]["id"]]
                if prefix != _prefix(payload):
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
        ticket = await self.budget.reserve((len(body) + 2048) * self.input_rate + payload["max_tokens"] * self.output_rate)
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
        inputs, outputs = data["usage"]["input_tokens"], data["usage"]["output_tokens"]
        if not (type(inputs) is int and inputs > 0 and type(outputs) is int and outputs >= 0):
            raise ValueError("Invalid Claude usage")
        cost = inputs * self.input_rate + outputs * self.output_rate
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
            self.tool_turns[calls[0].id] = (_prefix(payload), blocks)
        attempt = LLMProviderAttempt(1, "anthropic", self.model, "ok", round((time.perf_counter() - started) * 1000),
                                     bool(tools))
        return ParsedTurn(
            text=text, tool_calls=calls, model=self.model, prompt_tokens=inputs, completion_tokens=outputs,
            total_tokens=inputs + outputs, refusal=text if reason == "refusal" else "",
            finish_reason="tool_calls" if calls else "length" if reason == "max_tokens" else "stop",
        ).to_turn(feature=kwargs["feature"], provider="anthropic", requested_model=self.model,
                  attempts=[attempt], cost_usd=cost / 1_000_000)
