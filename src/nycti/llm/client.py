"""Metered provider router: SDK lifetimes, candidate policy, daily quota and cross-provider fallback.

Per-endpoint execution (wire formats, transport, busy retry, model health) lives in ``endpoint``.
The router owns one primary endpoint, at most one extra embedding pool and at most one fallback endpoint.
"""
from __future__ import annotations

import base64
import binascii
import logging
import math
import struct
from collections.abc import Callable
from contextlib import AsyncExitStack
from typing import Any, Unpack

from openai import AsyncOpenAI

from nycti.config import Settings
from nycti.llm.endpoint import (
    ChatEndpoint,
    ChatProvider,
    EndpointConfig,
    unavailable_error,
)
from nycti.llm.provider_policy import (
    ECONOMY_ONLY_FEATURES,
    ProviderCapabilities,
)
from nycti.llm.quota_execution import complete_chat_turn_with_quota
from nycti.llm.token_quota import DailyTokenQuota
from nycti.llm.transport import LLMTransport, OpenAISDKTransport
from nycti.llm.types import (
    EmbeddingResult,
    LLMChatTurn,
    LLMProviderAttempt,
    LLMUsage,
    TurnOptions,
    estimate_cost,
)

LOGGER = logging.getLogger(__name__)
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"


class OpenAIClient(ChatProvider):
    def __init__(
        self, settings: Settings, *, token_quota: DailyTokenQuota | None = None,
        transport: LLMTransport | None = None, client_factory: Callable[..., Any] = AsyncOpenAI,
    ) -> None:
        self.settings = settings
        self.token_quota = token_quota
        # Composition-root default; endpoints always receive their transport explicitly.
        transport = transport or OpenAISDKTransport()
        base_url = settings.openai_base_url
        embedding_key = settings.openai_embedding_api_key
        # Pass the official endpoint explicitly so blank OPENAI_BASE_URL cannot become a relative SDK URL.
        chat_url = base_url or DEFAULT_OPENAI_BASE_URL
        embed_url = settings.openai_embedding_base_url or (chat_url if embedding_key is None else DEFAULT_OPENAI_BASE_URL)
        embed_key = embedding_key or settings.openai_api_key
        self.primary = ChatEndpoint(
            client=client_factory(api_key=settings.openai_api_key, base_url=chat_url),
            transport=transport, base_url=base_url,
            config=EndpointConfig(
                openai_chat_model=settings.openai_chat_model,
                reasoning_effort=settings.openai_reasoning_effort or "",
                efficiency_reasoning_effort=settings.openai_efficiency_reasoning_effort or "",
                service_tier=settings.openai_service_tier or None,
            ),
        )
        # Embeddings share the chat pool unless a different key or endpoint is configured.
        self.embedding_client: Any = self.primary.client
        if (embed_url, embed_key) != (chat_url, settings.openai_api_key):
            self.embedding_client = client_factory(api_key=embed_key, base_url=embed_url)
        self.fallback_client: ChatEndpoint | None = None
        key, url, model = ((value or "").strip() for value in (
            settings.openai_fallback_api_key, settings.openai_fallback_base_url, settings.openai_fallback_chat_model,
        ))
        if key and url and model:
            # Chat-only and unmetered: no embedding pool, no configured effort or service tier, no own fallback.
            self.fallback_client = ChatEndpoint(
                client=client_factory(api_key=key, base_url=url), transport=transport, base_url=url,
                config=EndpointConfig(openai_chat_model=model),
            )

    @property
    def provider_capabilities(self) -> ProviderCapabilities:
        return self.primary.provider_capabilities

    async def close(self) -> None:
        """Release every owned SDK connection pool, even if another pool fails to close."""
        async with AsyncExitStack() as stack:
            stack.push_async_callback(self.primary.close)
            if self.embedding_client is not self.primary.client:
                stack.push_async_callback(self.embedding_client.close)
            if self.fallback_client is not None:
                stack.push_async_callback(self.fallback_client.close)

    async def create_embedding(self, *, model: str, feature: str, text: str | list[str]) -> EmbeddingResult:
        texts = [text.strip()] if isinstance(text, str) else [item.strip() for item in text]
        if not texts or not all(texts):
            raise ValueError("Embedding text must not be blank.")
        # Explicit encoding bypasses the SDK's optional NumPy/OpenBLAS decoder.
        response = await self.embedding_client.embeddings.create(
            model=model, input=texts[0] if len(texts) == 1 else texts, encoding_format="base64",
        )
        if not response.data:
            raise ValueError("No embedding data received.")
        # Compatible providers can return batch rows out of order. Never guess the mapping.
        rows = response.data
        if len(rows) != len(texts):
            raise ValueError("Incomplete embedding batch.")
        if len(rows) > 1:
            if any(type(getattr(row, "index", None)) is not int for row in rows):
                raise ValueError("Missing embedding index.")
            rows = sorted(rows, key=lambda row: row.index)
            if any(row.index != i for i, row in enumerate(rows)):
                raise ValueError("Invalid embedding indices.")
        usage = response.usage
        prompt_tokens = usage.prompt_tokens if usage else 0
        return EmbeddingResult(
            embeddings=[_decode_embedding(row.embedding) for row in rows],
            usage=LLMUsage(
                feature=feature, model=model, prompt_tokens=prompt_tokens, completion_tokens=0,
                total_tokens=usage.total_tokens if usage else prompt_tokens,
                estimated_cost_usd=estimate_cost(model, prompt_tokens, 0),
            ),
        )

    async def _turn(self, **options: Unpack[TurnOptions]) -> LLMChatTurn:
        quota = self.token_quota if self.provider_capabilities.name == "openai" else None
        return await complete_chat_turn_with_quota(quota=quota, complete=self._complete_routed, **options)

    async def _complete_routed(self, **options: Unpack[TurnOptions]) -> LLMChatTurn:
        """Primary candidates, then at most one fallback endpoint. One attempt list spans both routes."""
        model, feature = options["model"], options["feature"]
        fallback = self.fallback_client if self._can_use_cross_provider_fallback(model=model, feature=feature) else None
        attempts: list[LLMProviderAttempt] = []
        turn = await self.primary.complete_candidates(
            self._chat_model_candidates(model, feature=feature), attempts, may_continue=fallback is not None,
            **options,
        )
        if turn is not None:
            return turn
        if fallback is None:
            raise unavailable_error(model, attempts)
        # Every primary candidate failed recoverably or is cooling down. The fallback route is never
        # metered: it is called directly, not back through complete_chat_turn.
        fallback_model = fallback.chat_model
        LOGGER.warning("Primary chat provider failed feature=%s; falling back across providers to %s model=%s.",
                       feature, fallback.provider_capabilities.label, fallback_model)
        fallback_options = TurnOptions(**options)
        fallback_options["model"] = fallback_model
        turn = await fallback.complete_candidates([fallback_model], attempts, may_continue=False, **fallback_options)
        if turn is None:
            raise unavailable_error(fallback_model, attempts)
        turn.usage.requested_model = model
        return turn

    def _chat_model_candidates(self, model: str, *, feature: str = "") -> list[str]:
        """Router policy only; each endpoint filters its own cooling-down models when it runs them."""
        candidates = [model]
        if (model == self.settings.openai_chat_model and feature not in ECONOMY_ONLY_FEATURES
                and not (self.token_quota and self.token_quota.is_limited(model))):
            candidates.extend(self.settings.openai_chat_model_fallbacks)
        return list(dict.fromkeys(c for c in candidates if c))

    def _can_use_cross_provider_fallback(self, *, model: str, feature: str) -> bool:
        if self.fallback_client is None or feature in ECONOMY_ONLY_FEATURES:
            return False
        settings = self.settings
        return model in (
            settings.openai_chat_model, settings.openai_quick_model, settings.openai_deep_model,
            settings.openai_daily_token_fallback_model, settings.openai_memory_model, settings.openai_vision_model,
        )

    def is_model_available(self, model: str | None) -> bool:
        return self.primary.is_model_available(model)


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
