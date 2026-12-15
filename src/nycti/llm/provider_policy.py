from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlparse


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



def failover_cooldown_seconds(error_kind: ProviderErrorKind) -> float:
    return {
        ProviderErrorKind.DEPLOYMENT: 900.0,
        ProviderErrorKind.ACCESS_DENIED: 300.0,
        ProviderErrorKind.RATE_LIMIT: 20.0,
        ProviderErrorKind.TRANSIENT: 60.0,
    }.get(error_kind, 0.0)


def capabilities_for_base_url(base_url: str | None) -> ProviderCapabilities:
    normalized = str(base_url or "").strip().rstrip("/")
    hostname = (urlparse(normalized).hostname or "").casefold()
    label = normalized or "openai-default"
    name = "openai" if not normalized or hostname == "api.openai.com" else hostname or "openai-compatible"
    return ProviderCapabilities(name=name, label=label, native_tools=True, vision=True,
                                request_timeout_seconds=30, request_max_retries=0)


# First match wins: quota exhaustion must take precedence over a generic HTTP 429.
_ERROR_SIGNALS = {
    ProviderErrorKind.TOOL_INCOMPATIBLE: (
        "unsupported tool", "tools are not supported", "tool use is not supported",
        "invalid tool schema", "tool schema", "tool_choice is not supported",
    ),
    ProviderErrorKind.AUTHENTICATION: (
        "error code: 401", "status code: 401", "authenticationerror", "invalid api key",
        "incorrect api key", "missing api key", "unauthorized",
    ),
    ProviderErrorKind.DEPLOYMENT: (
        "invalid model", "unknown model", "unsupported model", "model not found", "no such model",
        "does not exist", "error code: 404", "status code: 404", "model prediction failed",
        "requires a dedicated deployment", "no deployed version was found",
        "restricted to shared compute", "dedicated nodepool",
    ),
    ProviderErrorKind.QUOTA_EXHAUSTED: (
        "insufficient_quota", "quota exceeded", "quota has been exceeded", "daily quota",
        "daily token limit", "daily usage limit", "resource exhausted",
    ),
    ProviderErrorKind.RATE_LIMIT: (
        "error code: 429", "status code: 429", "ratelimiterror", "rate limit", "too many requests",
        "model is busy", "busy processing",
    ),
    ProviderErrorKind.ACCESS_DENIED: (
        "error code: 403", "status code: 403", "403 forbidden", "permissiondeniederror",
        "permission denied", "access denied", "forbidden",
    ),
    ProviderErrorKind.TRANSIENT: (
        "took too long", "timeout", "timed out", "connection error", "temporarily unavailable",
        "service unavailable", "internal error", "server error", "server_error",
        "internal_server_error", "overloaded_error",
    ),
    ProviderErrorKind.INVALID_REQUEST: (
        "bad request", "invalid request", "unprocessable", "error code: 400", "status code: 400",
        "error code: 422", "status code: 422",
    ),
}


def classify_provider_error(exc: Exception) -> ProviderErrorKind:
    if isinstance(exc, TimeoutError):
        return ProviderErrorKind.TRANSIENT
    normalized = str(exc).casefold()
    for kind, signals in _ERROR_SIGNALS.items():
        if any(signal in normalized for signal in signals):
            return kind
    return ProviderErrorKind.UNKNOWN
