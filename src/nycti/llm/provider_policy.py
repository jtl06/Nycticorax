"""Provider-neutral policy: error kinds, failover, capabilities and reasoning rules."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from enum import StrEnum
from urllib.parse import urlparse

from nycti.llm.types import LLMProviderAttempt


class ProviderErrorKind(StrEnum):
    TOOL_INCOMPATIBLE = "tool_incompatible"
    AUTHENTICATION = "authentication"
    DEPLOYMENT = "deployment"
    QUOTA_EXHAUSTED = "quota_exhausted"
    RATE_LIMIT = "rate_limit"
    ACCESS_DENIED = "access_denied"
    TRANSIENT = "transient"
    INVALID_REQUEST = "invalid_request"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    name: str
    label: str
    native_tools: bool
    vision: bool
    request_timeout_seconds: float
    request_max_retries: int


_K = ProviderErrorKind
_COOLDOWN_SECONDS = {_K.DEPLOYMENT: 900.0, _K.ACCESS_DENIED: 300.0, _K.RATE_LIMIT: 20.0, _K.TRANSIENT: 60.0}
# Failures known to happen before provider inference; reservations for them are released.
RELEASABLE_ERROR_KINDS = frozenset({
    _K.TOOL_INCOMPATIBLE, _K.AUTHENTICATION, _K.DEPLOYMENT, _K.RATE_LIMIT, _K.ACCESS_DENIED, _K.INVALID_REQUEST,
})
# First match wins: quota exhaustion must take precedence over a generic HTTP 429.
_ERROR_SIGNALS = {
    _K.TOOL_INCOMPATIBLE: (
        "unsupported tool", "tools are not supported", "tool use is not supported",
        "invalid tool schema", "tool schema", "tool_choice is not supported",
    ),
    _K.AUTHENTICATION: (
        "error code: 401", "status code: 401", "authenticationerror", "invalid api key",
        "incorrect api key", "missing api key", "unauthorized",
    ),
    _K.DEPLOYMENT: (
        "invalid model", "unknown model", "unsupported model", "model not found", "no such model",
        "does not exist", "error code: 404", "status code: 404", "model prediction failed",
        "requires a dedicated deployment", "no deployed version was found",
        "restricted to shared compute", "dedicated nodepool",
    ),
    _K.QUOTA_EXHAUSTED: (
        "insufficient_quota", "quota exceeded", "quota has been exceeded", "daily quota",
        "daily token limit", "daily usage limit", "resource exhausted",
    ),
    _K.RATE_LIMIT: (
        "error code: 429", "status code: 429", "ratelimiterror", "rate limit", "too many requests",
        "model is busy", "busy processing",
    ),
    _K.ACCESS_DENIED: (
        "error code: 403", "status code: 403", "403 forbidden", "permissiondeniederror",
        "permission denied", "access denied", "forbidden",
    ),
    _K.TRANSIENT: (
        "took too long", "timeout", "timed out", "connection error", "temporarily unavailable",
        "service unavailable", "internal error", "server error", "server_error",
        "internal_server_error", "overloaded_error",
    ),
    _K.INVALID_REQUEST: (
        "bad request", "invalid request", "unprocessable", "error code: 400", "status code: 400",
        "error code: 422", "status code: 422",
    ),
}
EFFICIENCY_FEATURES = frozenset({
    "ambient_addressedness", "extended_context_summary", "deep_research_plan", "deep_research_reduce",
    "memory_consolidate", "memory_extract", "procedure_extract", "youtube_transcript_summary",
})
ECONOMY_ONLY_FEATURES = frozenset({"ambient_addressedness", "deep_research_plan", "deep_research_reduce"})
_GPT61_REASONING = ("gpt-6.1-terra", "gpt-6.1-sol")


def classify_provider_error(exc: Exception) -> ProviderErrorKind:
    if isinstance(exc, TimeoutError):
        return _K.TRANSIENT
    normalized = str(exc).casefold()
    for kind, signals in _ERROR_SIGNALS.items():
        if any(signal in normalized for signal in signals):
            return kind
    return _K.UNKNOWN


def failover_cooldown_seconds(error_kind: ProviderErrorKind) -> float:
    return _COOLDOWN_SECONDS.get(error_kind, 0.0)


def should_fail_over_chat_model(kind: ProviderErrorKind) -> bool:
    return failover_cooldown_seconds(kind) > 0


def should_retry_busy_foreground_chat(feature: str, exc: Exception) -> bool:
    return feature.startswith("chat_reply") and classify_provider_error(exc) == _K.RATE_LIMIT


def is_transient_provider_error(exc: Exception) -> bool:
    return classify_provider_error(exc) in {_K.RATE_LIMIT, _K.TRANSIENT}


def summarize_provider_error(exc: Exception) -> str:
    text = " ".join(re.sub(r"<[^>]+>", " ", " ".join(str(exc).split())).split())
    if len(text) > 240:
        text = text[:237].rstrip() + "..."
    return f"{type(exc).__name__}: {text}"


def offset_provider_attempts(attempts: object, *, offset: int) -> list[LLMProviderAttempt]:
    if not isinstance(attempts, list):
        return []
    return [replace(a, attempt=a.attempt + offset) for a in attempts if isinstance(a, LLMProviderAttempt)]


def capabilities_for_base_url(base_url: str | None) -> ProviderCapabilities:
    normalized = str(base_url or "").strip().rstrip("/")
    hostname = (urlparse(normalized).hostname or "").casefold()
    name = "openai" if not normalized or hostname == "api.openai.com" else hostname or "openai-compatible"
    return ProviderCapabilities(name=name, label=normalized or "openai-default", native_tools=True, vision=True,
                                request_timeout_seconds=30, request_max_retries=0)


def is_gpt61_reasoning_model(name: str) -> bool:
    return name in _GPT61_REASONING or name.startswith(tuple(f"{model}-" for model in _GPT61_REASONING))


def is_reasoning_model(model: str) -> bool:
    normalized = model.rsplit("/", 1)[-1].strip().casefold()
    return normalized.startswith(("gpt-5", "o1", "o3", "o4")) or is_gpt61_reasoning_model(normalized)


def reasoning_effort_for_model(*, model: str, effort: str) -> str:
    return effort if is_reasoning_model(model) else ""


def reasoning_effort_for_feature(
    *, feature: str, foreground_effort: str, efficiency_effort: str, override: str | None = None,
) -> str:
    if override:
        return override
    if feature in EFFICIENCY_FEATURES and efficiency_effort:
        return efficiency_effort
    return foreground_effort
