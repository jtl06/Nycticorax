"""OpenAI-compatible backend: candidate failover, cross-provider fallback and metered turns.

Both wire formats (Chat Completions here, Responses in ``responses_adapter``) build a request dict
and parse into ``ParsedTurn``; everything else in a turn is format-independent.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import math
import struct
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from types import SimpleNamespace
from typing import Any, Unpack

from openai import AsyncOpenAI

from nycti.config import Settings
from nycti.llm.provider_policy import (
    ECONOMY_ONLY_FEATURES,
    ProviderCapabilities,
    ProviderErrorKind,
    capabilities_for_base_url,
    classify_provider_error,
    failover_cooldown_seconds,
    is_reasoning_model,
    is_transient_provider_error as is_transient_provider_error,
    offset_provider_attempts,
    reasoning_effort_for_feature as _reasoning_effort_for_feature,
    reasoning_effort_for_model,
    should_fail_over_chat_model as _should_fail_over_chat_model,
    should_retry_busy_foreground_chat as _should_retry_busy_foreground_chat,
    summarize_provider_error as _summarize_provider_error,
)
from nycti.llm.quota_execution import TurnOptions, complete_chat_turn_with_quota
from nycti.llm.responses_adapter import (
    RESPONSES_OUTPUT_ITEMS_KEY,
    build_responses_request,
    parse_responses_turn,
    should_use_responses_api,
)
from nycti.llm.token_quota import DailyTokenQuota
from nycti.llm.tool_calls import LLMToolCall
from nycti.llm.transport import LLMTransport, OpenAISDKTransport, transport_timing
from nycti.llm.types import (
    DEFAULT_PRICING as DEFAULT_PRICING,
    EmbeddingResult,
    LLMChatTurn as LLMChatTurn,
    LLMProviderAttempt,
    LLMResult as LLMResult,
    LLMUsage as LLMUsage,
    ParsedTurn,
    estimate_cost,
)

LOGGER = logging.getLogger(__name__)
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
_FALLBACK_ROLES = ("chat", "quick", "deep", "daily_token_fallback", "memory", "vision")


class OpenAIClient:
    claude_budget = None
    token_quota: DailyTokenQuota | None = None

    def __init__(
        self, settings: Settings, *, token_quota: DailyTokenQuota | None = None,
        transport: LLMTransport | None = None, client_factory: Callable[..., Any] = AsyncOpenAI,
    ) -> None:
        self.settings = settings
        self.token_quota = token_quota
        self.transport = transport or OpenAISDKTransport()
        base_url = settings.openai_base_url
        embedding_key = settings.openai_embedding_api_key
        # Pass the official endpoint explicitly so blank OPENAI_BASE_URL cannot become a relative SDK URL.
        chat_url = base_url or DEFAULT_OPENAI_BASE_URL
        embed_url = settings.openai_embedding_base_url or (chat_url if embedding_key is None else DEFAULT_OPENAI_BASE_URL)
        embed_key = embedding_key or settings.openai_api_key
        self.client = client_factory(api_key=settings.openai_api_key, base_url=chat_url)
        self.embedding_client = self.client
        if (embed_url, embed_key) != (chat_url, settings.openai_api_key):
            self.embedding_client = client_factory(api_key=embed_key, base_url=embed_url)
        self.provider_capabilities = capabilities_for_base_url(base_url)
        self._unhealthy_chat_models_until: dict[str, float] = {}
        self.fallback_client: OpenAIClient | None = None
        key, url, model = (str(getattr(settings, f"openai_fallback_{name}", "") or "").strip()
                           for name in ("api_key", "base_url", "chat_model"))
        if key and url and model:
            fallback_settings = SimpleNamespace(
                openai_api_key=key, openai_base_url=url, openai_chat_model=model, openai_chat_model_fallbacks=(),
                openai_embedding_api_key=None, openai_embedding_base_url=None,
            )
            self.fallback_client = OpenAIClient(fallback_settings, client_factory=client_factory,  # type: ignore[arg-type]
                                                transport=self.transport)

    async def close(self) -> None:
        """Release every owned SDK connection pool, even if another pool fails to close."""
        async with AsyncExitStack() as stack:
            stack.push_async_callback(self.client.close)
            if self.embedding_client is not self.client:
                stack.push_async_callback(self.embedding_client.close)
            if self.fallback_client is not None:
                stack.push_async_callback(self.fallback_client.close)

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

    async def create_embedding(self, *, model: str, feature: str, text: str) -> EmbeddingResult:
        cleaned_text = text.strip()
        if not cleaned_text:
            raise ValueError("Embedding text must not be blank.")
        # Explicit encoding bypasses the SDK's optional NumPy/OpenBLAS decoder.
        response = await self.embedding_client.embeddings.create(
            model=model, input=cleaned_text, encoding_format="base64",
        )
        if not response.data:
            raise ValueError("No embedding data received.")
        usage = response.usage
        prompt_tokens = usage.prompt_tokens if usage else 0
        return EmbeddingResult(
            embedding=_decode_embedding(response.data[0].embedding),
            usage=LLMUsage(
                feature=feature, model=model, prompt_tokens=prompt_tokens, completion_tokens=0,
                total_tokens=usage.total_tokens if usage else prompt_tokens,
                estimated_cost_usd=estimate_cost(model, prompt_tokens, 0),
            ),
        )

    async def complete_chat_turn(
        self, *, model: str, feature: str, messages: list[dict[str, object]], max_tokens: int, temperature: float,
        tools: list[dict[str, object]] | None = None, use_native_tools: bool = True,
        reasoning_effort_override: str | None = None, request_timeout_seconds: float | None = None,
        request_max_retries: int | None = None,
    ) -> LLMChatTurn:
        # Daily token reservations meter only the official OpenAI endpoint.
        quota = self.token_quota if self.provider_capabilities.name == "openai" else None
        return await complete_chat_turn_with_quota(
            quota=quota, complete=self._complete_unmetered, model=model, feature=feature, messages=messages,
            max_tokens=max_tokens, temperature=temperature, tools=tools, use_native_tools=use_native_tools,
            reasoning_effort_override=reasoning_effort_override,
            request_timeout_seconds=request_timeout_seconds, request_max_retries=request_max_retries,
        )

    async def _complete_unmetered(self, **options: Unpack[TurnOptions]) -> LLMChatTurn:
        model, feature, messages = options["model"], options["feature"], options["messages"]
        candidates = self._chat_model_candidates(model, feature=feature)
        cross_provider = self._can_use_cross_provider_fallback(model=model, feature=feature)
        attempts: list[LLMProviderAttempt] = []
        effort = _reasoning_effort_for_feature(
            feature=feature,
            foreground_effort=str(getattr(self.settings, "openai_reasoning_effort", "") or ""),
            efficiency_effort=str(getattr(self.settings, "openai_efficiency_reasoning_effort", "") or ""),
            override=options["reasoning_effort_override"],
        )
        capabilities = self.provider_capabilities
        for index, candidate in enumerate(candidates):
            responses = should_use_responses_api(provider_name=capabilities.name, model=candidate)
            tools = options["tools"] if options["use_native_tools"] and (responses or capabilities.native_tools) else None
            max_tokens, temperature = options["max_tokens"], options["temperature"]
            if responses:
                request = build_responses_request(
                    model=candidate, messages=messages, max_tokens=max_tokens, temperature=temperature,
                    reasoning_effort=reasoning_effort_for_model(model=candidate, effort=effort), tools=tools,
                    service_tier=getattr(self.settings, "openai_service_tier", None) or None,
                )
            else:
                request = _build_chat_completion_request(
                    model=candidate, messages=_without_responses_output_items(messages), max_tokens=max_tokens,
                    temperature=temperature, capabilities=capabilities, reasoning_effort=effort,
                )
                if tools:
                    request["tools"] = tools
            LOGGER.info(
                "%s attempt feature=%s provider=%s requested_model=%s model=%s candidate=%d/%d "
                "reasoning_effort=%s tool_count=%d message_count=%d.",
                "Responses" if responses else "Chat completion", feature, capabilities.label, model, candidate,
                index + 1, len(candidates), effort or "default", len(tools or []), len(messages),
            )
            try:
                data = await self._request_turn(request, model=candidate, feature=feature, responses=responses,
                                                attempts=attempts, timeout_seconds=options["request_timeout_seconds"],
                                                max_retries=options["request_max_retries"])
            except Exception as exc:
                kind = classify_provider_error(exc)
                has_next = index + 1 < len(candidates)
                fail_over = _should_fail_over_chat_model(kind) and (has_next or cross_provider)
                if kind == ProviderErrorKind.DEPLOYMENT or fail_over:
                    self._mark_chat_model_unhealthy(candidate, kind)
                if not fail_over:
                    raise
                if has_next:
                    LOGGER.warning("Model %s failed; trying %s. error=%s",
                                   candidate, candidates[index + 1], _summarize_provider_error(exc))
                continue
            self._unhealthy_chat_models_until.pop(candidate, None)
            return data.to_turn(feature=feature, provider=capabilities.name, requested_model=model, attempts=attempts)
        # All candidates failed with recoverable errors, or are already cooling down.
        if not cross_provider:
            raise RuntimeError(f"All configured candidates for chat model {model!r} are temporarily unavailable.")
        return await self._complete_cross_provider_fallback(options, attempts)

    async def _request_turn(
        self, request: dict[str, object], *, model: str, feature: str, responses: bool,
        attempts: list[LLMProviderAttempt], timeout_seconds: float | None, max_retries: int | None,
    ) -> ParsedTurn:
        if timeout_seconds is None and max_retries is None:
            timeout_seconds = self.provider_capabilities.request_timeout_seconds
            max_retries = self.provider_capabilities.request_max_retries
        parse = parse_responses_turn if responses else _parse_chat_completion
        # Only foreground Chat Completions gets a single busy retry. Never strip tools or context.
        retry = not responses

        def record(status: str, started: float, ended: float, **extra: Any) -> None:
            attempts.append(LLMProviderAttempt(
                attempt=len(attempts) + 1, provider=self.provider_capabilities.name, model=model, status=status,
                latency_ms=round((ended - started) * 1000), native_tools="tools" in request,
                request_ms=transport_timing(self.transport).request_ms, **extra,
            ))

        while True:
            started = time.perf_counter()
            try:
                raw = await self.transport.create(client=self.client, request=request, responses=responses,
                                                  timeout_seconds=timeout_seconds, max_retries=max_retries)
                parse_started = time.perf_counter()
                data = parse(raw, requested_model=model)
            except Exception as exc:
                _attach_debug_request(exc, request)
                record("error", started, time.perf_counter(), error=_summarize_provider_error(exc))
                _attach_attempts(exc, attempts)
                if retry and _should_retry_busy_foreground_chat(feature, exc):
                    retry = False
                    await asyncio.sleep(1.0)
                    continue
                raise
            finished = time.perf_counter()
            record("ok", started, finished if responses else parse_started,
                   parse_ms=round((finished - parse_started) * 1000))
            return data

    def _chat_model_candidates(self, model: str, *, feature: str = "") -> list[str]:
        candidates = [model]
        if (model == self.settings.openai_chat_model and feature not in ECONOMY_ONLY_FEATURES
                and not (self.token_quota and self.token_quota.is_limited(model))):
            candidates.extend(getattr(self.settings, "openai_chat_model_fallbacks", ()))
        return [c for c in dict.fromkeys(c for c in candidates if c) if not self._is_chat_model_unhealthy(c)]

    def _can_use_cross_provider_fallback(self, *, model: str, feature: str) -> bool:
        if self.fallback_client is None or feature in ECONOMY_ONLY_FEATURES:
            return False
        return any(model == getattr(self.settings, f"openai_{role}_model", None) for role in _FALLBACK_ROLES)

    async def _complete_cross_provider_fallback(
        self, options: TurnOptions, prior: list[LLMProviderAttempt],
    ) -> LLMChatTurn:
        fallback = self.fallback_client
        assert fallback is not None
        LOGGER.warning("Primary chat provider failed feature=%s; falling back across providers to %s model=%s.",
                       options["feature"], fallback.provider_capabilities.label, fallback.settings.openai_chat_model)
        try:
            turn = await fallback.complete_chat_turn(**{**options, "model": fallback.settings.openai_chat_model})
        except Exception as exc:
            later = offset_provider_attempts(getattr(exc, "nycti_provider_attempts", []), offset=len(prior))
            _attach_attempts(exc, [*prior, *later])
            raise
        turn.usage.requested_model = options["model"]
        turn.usage.attempt += len(prior)
        turn.provider_attempts = [*prior, *offset_provider_attempts(turn.provider_attempts, offset=len(prior))]
        return turn

    def _is_chat_model_unhealthy(self, model: str) -> bool:
        unhealthy_until = self._unhealthy_chat_models_until.get(model)
        if unhealthy_until is not None and unhealthy_until <= time.monotonic():
            self._unhealthy_chat_models_until.pop(model, None)
            return False
        return unhealthy_until is not None

    def is_model_available(self, model: str | None) -> bool:
        normalized = str(model or "").strip()
        return bool(normalized) and not self._is_chat_model_unhealthy(normalized)

    def _mark_chat_model_unhealthy(self, model: str, error_kind: ProviderErrorKind = ProviderErrorKind.DEPLOYMENT) -> None:
        cooldown_seconds = failover_cooldown_seconds(error_kind)
        if cooldown_seconds > 0:
            self._unhealthy_chat_models_until[model] = time.monotonic() + cooldown_seconds


def _build_chat_completion_request(
    *, model: str, messages: list[dict[str, object]], max_tokens: int, temperature: float,
    capabilities: ProviderCapabilities | None = None, reasoning_effort: str = "",
) -> dict[str, object]:
    provider = capabilities or capabilities_for_base_url("https://openai-compatible.invalid/v1")
    effort = reasoning_effort_for_model(model=model, effort=reasoning_effort)
    token_field = "max_completion_tokens" if provider.name == "openai" and is_reasoning_model(model) else "max_tokens"
    return {"model": model, "messages": messages, token_field: max_tokens,
            **({"reasoning_effort": effort} if effort else {"temperature": temperature})}


def _parse_chat_completion(completion: Any, *, requested_model: str) -> ParsedTurn:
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


def _without_responses_output_items(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    if not any(RESPONSES_OUTPUT_ITEMS_KEY in message for message in messages):
        return messages
    return [{k: v for k, v in message.items() if k != RESPONSES_OUTPUT_ITEMS_KEY} for message in messages]


def _decode_embedding(value: object) -> list[float]:
    if isinstance(value, str):
        try:
            raw = base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("Invalid base64 embedding.") from exc
        if len(raw) % 4:
            raise ValueError("Embedding bytes must contain complete float32 values.")
        vector = [item[0] for item in struct.iter_unpack("<f", raw)]
    elif isinstance(value, list):
        # Some compatible providers return float arrays even when base64 is requested.
        if any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in value):
            raise ValueError("Embedding array must contain numbers.")
        vector = [float(item) for item in value]
    else:
        raise ValueError("Embedding must be a base64 string or numeric array.")
    if not vector or not all(math.isfinite(item) for item in vector):
        raise ValueError("Embedding must contain finite values and cannot be empty.")
    return vector


def _redact_request(value: object) -> object:
    if isinstance(value, list):
        return [_redact_request(item) for item in value]
    if isinstance(value, dict):
        return {str(key): "[encrypted reasoning omitted]" if key == "encrypted_content" else _redact_request(item)
                for key, item in value.items()}
    return value


def _attach_debug_request(exc: Exception, request: dict[str, object]) -> None:
    try:
        exc.nycti_request_json = json.dumps(  # type: ignore[attr-defined]
            _redact_request(request), ensure_ascii=False, indent=2, sort_keys=True, default=str,
        )
    except Exception:
        return


def _attach_attempts(exc: Exception, attempts: list[LLMProviderAttempt]) -> None:
    try:
        exc.nycti_provider_attempts = list(attempts)  # type: ignore[attr-defined]
    except Exception:
        pass
