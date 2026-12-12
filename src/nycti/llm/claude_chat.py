"""First-party Messages API route scoped to one foreground conversation."""
import json
import logging
import time

import httpx

from nycti.llm.tool_calls import LLMToolCall
from nycti.llm.types import LLMChatTurn, LLMProviderAttempt, LLMUsage

LOGGER = logging.getLogger(__name__)
# Model, effort, speed, microdollars per input/output token. No hosted tools or cache writes.
PROFILES = {
    "opus-medium": ("claude-opus-5-5", "medium", "standard", 4, 20),
    "fable-low-fast": ("claude-fable-5-2", "low", "fast", 16, 80),
}


class ClaudeChat:
    def __init__(self, fallback, *, transport=None):
        self.fallback = fallback
        self.budget = fallback.claude_budget
        self.transport = transport
        self.model, self.effort, self.speed, self.input_rate, self.output_rate = PROFILES[
            fallback.settings.anthropic_chat_profile
        ]
        self.disabled = False
        # Keep signed reasoning out of Discord, diagnostics and fallback requests.
        self.tool_turns = {}

    def _payload(self, messages, tools, max_tokens):
        history = []
        system = []
        for message in messages:
            role, content = message["role"], message["content"]
            if role == "system":
                system.append(content)
                continue
            if role == "tool":
                role = "user"
                blocks = [{"type": "tool_result", "tool_use_id": message["tool_call_id"],
                           "content": content}]
            elif message.get("tool_calls"):
                blocks = self.tool_turns[message["tool_calls"][0]["id"]]
            else:
                blocks = [{"type": "text", "text": content}]
            if history and history[-1]["role"] == role:
                history[-1]["content"].extend(blocks)
            else:
                history.append({"role": role, "content": list(blocks)})
        payload = {"model": self.model, "messages": history, "max_tokens": max_tokens,
                   "output_config": {"effort": self.effort}}
        if system:
            payload["system"] = "\n\n".join(system)
        if self.speed == "fast":
            payload["speed"] = "fast"
        if tools:
            payload["tools"] = [
                {"name": f["name"], "description": f.get("description", ""),
                 "input_schema": f["parameters"]}
                for f in (tool["function"] for tool in tools)
            ]
        return payload

    async def complete_chat_turn(self, **kwargs):
        if not self.disabled and all(isinstance(m.get("content"), str) for m in kwargs["messages"]):
            try:
                turn = await self._attempt(kwargs)
                if turn is not None:
                    return turn
            except Exception as exc:
                LOGGER.warning("Claude unavailable (%s); using configured route.", type(exc).__name__)
        self.disabled = True
        return await self.fallback.complete_chat_turn(**kwargs)

    async def _attempt(self, kwargs):
        started = time.perf_counter()
        tools = kwargs["tools"] if kwargs["use_native_tools"] else None
        payload = self._payload(kwargs["messages"], tools, kwargs["max_tokens"])
        # Reserve for serialized text, tool framing and the full output budget.
        body = json.dumps(payload, ensure_ascii=False).encode()
        bound = (len(body) + 2048) * self.input_rate + payload["max_tokens"] * self.output_rate
        ticket = await self.budget.reserve(bound)
        if ticket is None:
            LOGGER.info("Claude rolling budget unavailable; using configured route.")
            return None
        # Ambiguous failures and cancellation leave the full hold in place.
        async with httpx.AsyncClient(transport=self.transport, timeout=kwargs["request_timeout_seconds"] or 30) as client:
            response = await client.post("https://api.anthropic.com/v1/messages", content=body,
                headers={"x-api-key": self.fallback.settings.anthropic_api_key,
                         "anthropic-version": "2023-06-01", "content-type": "application/json"})
        if response.status_code in (400, 401, 402, 403, 404, 413, 429):
            await self.budget.settle(ticket, 0)
            LOGGER.warning("Claude rejected request (HTTP %s).", response.status_code)
            return None
        response.raise_for_status()
        data = response.json()
        usage = data["usage"]
        inputs, outputs = usage["input_tokens"], usage["output_tokens"]
        if not (type(inputs) is int and inputs > 0 and type(outputs) is int and outputs >= 0):
            raise ValueError("Invalid Claude usage")
        cost = inputs * self.input_rate + outputs * self.output_rate
        try:
            await self.budget.settle(ticket, cost)
        except Exception:
            LOGGER.warning("Claude settlement failed; keeping original reservation.")
            self.disabled = True
        blocks = data["content"]
        text = "\n".join(b["text"] for b in blocks if b["type"] == "text").strip()
        calls = [LLMToolCall(b["id"], b["name"], json.dumps(b["input"])) for b in blocks
                 if b["type"] == "tool_use"]
        reason = data["stop_reason"]
        if reason == "refusal":
            calls = []
            text = text or "I can't help with that request."
        if calls:
            if reason != "tool_use":
                return None
            self.tool_turns[calls[0].id] = blocks
        elapsed = round((time.perf_counter() - started) * 1000)
        return LLMChatTurn(
            text=text, raw_text=text, reasoning_content="", tool_calls=calls,
            finish_reason="tool_calls" if calls else "length" if reason == "max_tokens" else "stop",
            refusal=text if reason == "refusal" else "",
            usage=LLMUsage(kwargs["feature"], self.model, inputs, outputs, inputs + outputs,
                           cost / 1_000_000, provider="anthropic", requested_model=self.model),
            provider_attempts=[LLMProviderAttempt(1, "anthropic", self.model, "ok", elapsed, bool(tools))],
        )
