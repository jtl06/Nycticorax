"""One OpenAI-compatible chat endpoint: SDK pool, transport, wire format and model health.

An endpoint never routes to another endpoint and never meters tokens; ``OpenAIClient`` does both.
Callers own the attempt list so a router can number attempts across endpoints without offsets.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Unpack

from nycti.llm.provider_policy import (
    ProviderCapabilities,
    ProviderErrorKind,
    capabilities_for_base_url,
    classify_provider_error,
    failover_cooldown_seconds,
    is_reasoning_model,
    reasoning_effort_for_feature,
    reasoning_effort_for_model,
    should_fail_over_chat_model,
    should_retry_busy_foreground_chat,
    summarize_provider_error,
)
from nycti.llm.responses_adapter import (
    RESPONSES_OUTPUT_ITEMS_KEY,
    build_responses_request,
    parse_responses_turn,
    should_use_responses_api,
)
from nycti.llm.tool_calls import LLMToolCall
from nycti.llm.transport import LLMTransport
from nycti.llm.types import LLMChatTurn, LLMProviderAttempt, LLMResult, ParsedTurn, TurnOptions

# Keep the historical logger name so log routing and filters are unchanged by the module split.
LOGGER = logging.getLogger("nycti.llm.client")
_REDACTED_REASONING = "[encrypted reasoning omitted]"


@dataclass(frozen=True, slots=True)
class EndpointConfig:
    """Typed per-endpoint request policy. ``openai_chat_model`` is the endpoint's own default model."""

    openai_chat_model: str = ""
    reasoning_effort: str = ""
    efficiency_reasoning_effort: str = ""
    service_tier: str | None = None


class ChatProvider(ABC):
    """Normalize public turn options once, before quota or endpoint handling."""

    async def complete_chat(
        self, *, model: str, feature: str, messages: list[dict[str, object]], max_tokens: int, temperature: float,
        reasoning_effort_override: str | None = None, request_timeout_seconds: float | None = None,
        request_max_retries: int | None = None,
    ) -> LLMResult:
        turn = await self.complete_chat_turn(
            model=model, feature=feature, messages=messages, max_tokens=max_tokens, temperature=temperature,
            reasoning_effort_override=reasoning_effort_override,
            request_timeout_seconds=request_timeout_seconds, request_max_retries=request_max_retries,
        )
        return LLMResult(text=turn.text, usage=turn.usage)

    async def complete_chat_turn(
        self, *, model: str, feature: str, messages: list[dict[str, object]], max_tokens: int, temperature: float,
        tools: list[dict[str, object]] | None = None, use_native_tools: bool = True,
        reasoning_effort_override: str | None = None, request_timeout_seconds: float | None = None,
        request_max_retries: int | None = None,
    ) -> LLMChatTurn:
        return await self._turn(
            model=model, feature=feature, messages=messages, max_tokens=max_tokens, temperature=temperature,
            tools=tools, use_native_tools=use_native_tools, reasoning_effort_override=reasoning_effort_override,
            request_timeout_seconds=request_timeout_seconds, request_max_retries=request_max_retries,
        )

    @abstractmethod
    async def _turn(self, **options: Unpack[TurnOptions]) -> LLMChatTurn: ...


class ChatEndpoint(ChatProvider):
    def __init__(
        self, *, client: Any, transport: LLMTransport, base_url: str | None,
        config: EndpointConfig = EndpointConfig(),
    ) -> None:
        self.client = client
        self.transport = transport
        self.settings = config
        self.provider_capabilities: ProviderCapabilities = capabilities_for_base_url(base_url)
        self._unhealthy_until: dict[str, float] = {}

    @property
    def chat_model(self) -> str:
        return self.settings.openai_chat_model

    async def close(self) -> None:
        await self.client.close()

    def is_model_available(self, model: str | None) -> bool:
        normalized = str(model or "").strip()
        return bool(normalized) and not self.is_unhealthy(normalized)

    def is_unhealthy(self, model: str) -> bool:
        unhealthy_until = self._unhealthy_until.get(model)
        if unhealthy_until is not None and unhealthy_until <= time.monotonic():
            self._unhealthy_until.pop(model, None)
            return False
        return unhealthy_until is not None

    def mark_unhealthy(self, model: str, error_kind: ProviderErrorKind = ProviderErrorKind.DEPLOYMENT) -> None:
        cooldown_seconds = failover_cooldown_seconds(error_kind)
        if cooldown_seconds > 0:
            self._unhealthy_until[model] = time.monotonic() + cooldown_seconds

    # Standalone, unmetered use (for example the economy research client). No cross-endpoint routing.
    async def _turn(self, **options: Unpack[TurnOptions]) -> LLMChatTurn:
        attempts: list[LLMProviderAttempt] = []
        turn = await self.complete_candidates([options["model"]], attempts, may_continue=False, **options)
        if turn is None:
            raise unavailable_error(options["model"], attempts)
        return turn

    async def complete_candidates(
        self, candidates: Sequence[str], attempts: list[LLMProviderAttempt], *, may_continue: bool,
        **options: Unpack[TurnOptions],
    ) -> LLMChatTurn | None:
        """Try healthy candidates in order; ``None`` means each failed recoverably or is cooling down.

        ``may_continue`` says whether the caller has another route after the last candidate, which
        decides whether a recoverable failure on it is swallowed. Other failures always raise.
        """
        model, feature, messages = options["model"], options["feature"], options["messages"]
        healthy = [candidate for candidate in candidates if not self.is_unhealthy(candidate)]
        effort = reasoning_effort_for_feature(
            feature=feature, foreground_effort=self.settings.reasoning_effort,
            efficiency_effort=self.settings.efficiency_reasoning_effort,
            override=options["reasoning_effort_override"],
        )
        capabilities = self.provider_capabilities
        for index, candidate in enumerate(healthy):
            request, responses, tools = self._build_request(candidate, options, effort)
            LOGGER.info(
                "%s attempt feature=%s provider=%s requested_model=%s model=%s candidate=%d/%d "
                "reasoning_effort=%s tool_count=%d message_count=%d.",
                "Responses" if responses else "Chat completion", feature, capabilities.label, model, candidate,
                index + 1, len(healthy), effort or "default", len(tools or []), len(messages),
            )
            try:
                data = await self._request_turn(
                    request, model=candidate, feature=feature, responses=responses, attempts=attempts,
                    timeout_seconds=options["request_timeout_seconds"], max_retries=options["request_max_retries"],
                )
            except Exception as exc:
                kind = classify_provider_error(exc)
                has_next = index + 1 < len(healthy)
                fail_over = should_fail_over_chat_model(kind) and (has_next or may_continue)
                if kind == ProviderErrorKind.DEPLOYMENT or fail_over:
                    self.mark_unhealthy(candidate, kind)
                if not fail_over:
                    raise
                if has_next:
                    LOGGER.warning("Model %s failed; trying %s. error=%s",
                                   candidate, healthy[index + 1], summarize_provider_error(exc))
                continue
            self._unhealthy_until.pop(candidate, None)
            return data.to_turn(feature=feature, provider=capabilities.name, requested_model=model, attempts=attempts)
        return None

    def _build_request(
        self, candidate: str, options: TurnOptions, effort: str,
    ) -> tuple[dict[str, object], bool, list[dict[str, object]] | None]:
        capabilities = self.provider_capabilities
        responses = should_use_responses_api(provider_name=capabilities.name, model=candidate)
        tools = options["tools"] if options["use_native_tools"] else None
        messages, max_tokens, temperature = options["messages"], options["max_tokens"], options["temperature"]
        if responses:
            request = build_responses_request(
                model=candidate, messages=messages, max_tokens=max_tokens, temperature=temperature,
                reasoning_effort=reasoning_effort_for_model(model=candidate, effort=effort), tools=tools,
                service_tier=self.settings.service_tier or None,
            )
        else:
            request = build_chat_completion_request(
                model=candidate, messages=without_responses_output_items(messages), max_tokens=max_tokens,
                temperature=temperature, capabilities=capabilities, reasoning_effort=effort,
            )
            if tools:
                request["tools"] = tools
        return request, responses, tools

    async def _request_turn(
        self, request: dict[str, object], *, model: str, feature: str, responses: bool,
        attempts: list[LLMProviderAttempt], timeout_seconds: float | None, max_retries: int | None,
    ) -> ParsedTurn:
        if timeout_seconds is None and max_retries is None:
            timeout_seconds = self.provider_capabilities.request_timeout_seconds
            max_retries = self.provider_capabilities.request_max_retries
        parse = parse_responses_turn if responses else parse_chat_completion
        # Only foreground Chat Completions gets a single busy retry. Never strip tools or context.
        retry = not responses
        provider = self.provider_capabilities.name

        def record(status: str, started: float, received: float, ended: float, **extra: Any) -> None:
            attempts.append(LLMProviderAttempt(
                attempt=len(attempts) + 1, provider=provider, model=model, status=status,
                latency_ms=_elapsed_ms(started, ended), native_tools="tools" in request,
                request_ms=_elapsed_ms(started, received), **extra,
            ))

        while True:
            # The endpoint times its own transport call, so injected transports need no timing hooks.
            started, received = time.perf_counter(), 0.0
            try:
                raw = await self.transport.create(client=self.client, request=request, responses=responses,
                                                  timeout_seconds=timeout_seconds, max_retries=max_retries)
                received = time.perf_counter()
                data = parse(raw, requested_model=model)
            except Exception as exc:
                failed = time.perf_counter()
                attach_debug_request(exc, request)
                # A parse failure keeps its completed request time; a transport failure spans the attempt.
                record("error", started, received or failed, failed, error=summarize_provider_error(exc))
                attach_attempts(exc, attempts)
                if retry and should_retry_busy_foreground_chat(feature, exc):
                    retry = False
                    await asyncio.sleep(1.0)
                    continue
                raise
            finished = time.perf_counter()
            record("ok", started, received, finished if responses else received,
                   parse_ms=_elapsed_ms(received, finished))
            return data


def _elapsed_ms(started: float, ended: float) -> int:
    return max(round((ended - started) * 1000), 0)


def unavailable_error(model: str, attempts: list[LLMProviderAttempt]) -> RuntimeError:
    error = RuntimeError(f"All configured candidates for chat model {model!r} are temporarily unavailable.")
    attach_attempts(error, attempts)
    return error


def build_chat_completion_request(
    *, model: str, messages: list[dict[str, object]], max_tokens: int, temperature: float,
    capabilities: ProviderCapabilities | None = None, reasoning_effort: str = "",
) -> dict[str, object]:
    provider = capabilities or capabilities_for_base_url("https://openai-compatible.invalid/v1")
    effort = reasoning_effort_for_model(model=model, effort=reasoning_effort)
    token_field = "max_completion_tokens" if provider.name == "openai" and is_reasoning_model(model) else "max_tokens"
    request: dict[str, object] = dict(model=model, messages=messages)
    request[token_field] = max_tokens
    if effort:
        request["reasoning_effort"] = effort
    else:
        request["temperature"] = temperature
    return request


def parse_chat_completion(completion: Any, *, requested_model: str) -> ParsedTurn:
    choice = completion.choices[0]
    message = choice.message
    content = (message.content or "").strip()
    tool_calls = [
        LLMToolCall(id=call.id, name=name, arguments=getattr(function, "arguments", "") or "")
        for call in message.tool_calls or []
        if (name := getattr((function := getattr(call, "function", None)), "name", ""))
    ]
    usage = completion.usage
    prompt_tokens = usage.prompt_tokens if usage else 0
    completion_tokens = usage.completion_tokens if usage else 0
    return ParsedTurn(
        text=content, tool_calls=tool_calls, finish_reason=str(getattr(choice, "finish_reason", "") or ""),
        model=requested_model, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
        total_tokens=usage.total_tokens if usage else prompt_tokens + completion_tokens,
        reasoning_content=(getattr(message, "reasoning_content", None) or "").strip(),
    )


def without_responses_output_items(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    if not any(RESPONSES_OUTPUT_ITEMS_KEY in message for message in messages):
        return messages
    return [
        dict((key, value) for key, value in message.items() if key != RESPONSES_OUTPUT_ITEMS_KEY)
        for message in messages
    ]


def redact_request(value: object) -> object:
    if isinstance(value, list):
        return [redact_request(item) for item in value]
    if isinstance(value, dict):
        return dict(
            (str(key), _REDACTED_REASONING if key == "encrypted_content" else redact_request(item))
            for key, item in value.items()
        )
    return value


def attach_debug_request(exc: Exception, request: dict[str, object]) -> None:
    try:
        exc.nycti_request_json = json.dumps(  # type: ignore[attr-defined]
            redact_request(request), ensure_ascii=False, indent=2, sort_keys=True, default=str,
        )
    except Exception:
        return


def attach_attempts(exc: Exception, attempts: list[LLMProviderAttempt]) -> None:
    try:
        exc.nycti_provider_attempts = list(attempts)  # type: ignore[attr-defined]
    except Exception:
        pass
