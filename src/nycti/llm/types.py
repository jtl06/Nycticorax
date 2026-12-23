from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, TypedDict, Unpack

from nycti.llm.tool_calls import LLMToolCall


@dataclass(slots=True)
class LLMUsage:
    feature: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    estimated_cost_usd: float
    provider: str = "openai-default"
    requested_model: str = ""
    attempt: int = 1
    cached_prompt_tokens: int = 0
    reasoning_tokens: int = 0
    cache_write_tokens: int = 0
    cache_savings_micro_usd: int | None = None


@dataclass(slots=True)
class LLMResult:
    text: str
    usage: LLMUsage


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

class ChatModel(Protocol):
    """One conversation's model, independent of transport and provider selection."""

    async def complete_chat_turn(self, **options: Unpack[TurnOptions]) -> LLMChatTurn: ...


class TextModel(Protocol):
    """Background features request a text completion, not a specific provider or SDK."""

    async def complete_chat(
        self, *, model: str, feature: str, messages: list[dict[str, object]], max_tokens: int, temperature: float,
        reasoning_effort_override: str | None = None, request_timeout_seconds: float | None = None,
        request_max_retries: int | None = None,
    ) -> LLMResult: ...


@dataclass(slots=True)
class EmbeddingResult:
    embeddings: list[list[float]]
    usage: LLMUsage

    @property
    def embedding(self) -> list[float]:
        """A retrieval query must produce exactly one vector."""
        vector, = self.embeddings
        return vector


class MemoryModel(TextModel, Protocol):
    """Memory uses text extraction and, when enabled, a separate embedding request."""

    async def create_embedding(self, *, model: str, feature: str, text: str | list[str]) -> EmbeddingResult: ...


@dataclass(frozen=True, slots=True)
class LLMProviderAttempt:
    attempt: int
    provider: str
    model: str
    status: str
    latency_ms: int
    native_tools: bool
    error: str = ""
    request_ms: int = 0
    parse_ms: int = 0


@dataclass(slots=True)
class LLMChatTurn:
    text: str
    raw_text: str
    usage: LLMUsage
    tool_calls: list[LLMToolCall]
    reasoning_content: str
    finish_reason: str
    provider_attempts: list[LLMProviderAttempt] = field(default_factory=list)
    refusal: str = ""
    incomplete_details: dict[str, object] = field(default_factory=dict)
    response_output_items: list[dict[str, object]] = field(default_factory=list)


@dataclass(slots=True)
class ParsedTurn:
    """Backend contract: every wire format parses provider output into this shape."""

    text: str
    tool_calls: list[LLMToolCall]
    finish_reason: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    reasoning_content: str = ""
    cached_prompt_tokens: int = 0
    reasoning_tokens: int = 0
    refusal: str = ""
    incomplete_details: dict[str, object] = field(default_factory=dict)
    response_output_items: list[dict[str, object]] = field(default_factory=list)
    cache_write_tokens: int = 0
    cache_savings_micro_usd: int | None = None

    def to_turn(
        self, *, feature: str, provider: str, requested_model: str,
        attempts: list[LLMProviderAttempt], cost_usd: float | None = None,
    ) -> LLMChatTurn:
        if cost_usd is None:
            cost_usd = estimate_cost(self.model, self.prompt_tokens, self.completion_tokens)
        usage = LLMUsage(
            feature, self.model, self.prompt_tokens, self.completion_tokens, self.total_tokens, cost_usd,
            provider=provider, requested_model=requested_model, attempt=len(attempts),
            cached_prompt_tokens=self.cached_prompt_tokens, reasoning_tokens=self.reasoning_tokens,
            cache_write_tokens=self.cache_write_tokens, cache_savings_micro_usd=self.cache_savings_micro_usd,
        )
        return LLMChatTurn(
            text=self.text, raw_text=self.text, usage=usage, tool_calls=self.tool_calls,
            reasoning_content=self.reasoning_content, finish_reason=self.finish_reason,
            provider_attempts=attempts, refusal=self.refusal,
            incomplete_details=self.incomplete_details, response_output_items=self.response_output_items,
        )


@dataclass(frozen=True, slots=True)
class ModelPricing:
    input_per_million: float
    output_per_million: float


DEFAULT_PRICING: dict[str, ModelPricing] = {
    # Standard short-context base rates; telemetry remains an approximate estimate.
    "gpt-6.1-terra": ModelPricing(input_per_million=1.00, output_per_million=5.00),
    "gpt-5.6-luna": ModelPricing(input_per_million=1.00, output_per_million=6.00),
    "gpt-5.6-terra": ModelPricing(input_per_million=2.50, output_per_million=15.00),
    "deepseek-ai/DeepSeek-V4-Pro": ModelPricing(input_per_million=1.30, output_per_million=2.60),
    "gpt-4.1-mini": ModelPricing(input_per_million=0.40, output_per_million=1.60),
    "gpt-4.1-nano": ModelPricing(input_per_million=0.10, output_per_million=0.40),
    "text-embedding-3-small": ModelPricing(input_per_million=0.02, output_per_million=0.0),
    "text-embedding-3-large": ModelPricing(input_per_million=0.13, output_per_million=0.0),
}


def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    pricing = DEFAULT_PRICING.get(model)
    if pricing is None:
        lower = model.lower()
        if "nano" in lower:
            pricing = ModelPricing(0.10, 0.40)
        elif "mini" in lower:
            pricing = ModelPricing(0.40, 1.60)
        else:
            return 0.0
    prompt_cost = (prompt_tokens / 1_000_000) * pricing.input_per_million
    completion_cost = (completion_tokens / 1_000_000) * pricing.output_per_million
    return round(prompt_cost + completion_cost, 8)
