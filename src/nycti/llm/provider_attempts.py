from __future__ import annotations

from dataclasses import replace
import re

from nycti.llm.provider_policy import ProviderErrorKind, classify_provider_error, failover_cooldown_seconds
from nycti.llm.types import LLMProviderAttempt


def should_fail_over_chat_model(kind: ProviderErrorKind) -> bool:
    return failover_cooldown_seconds(kind) > 0


def should_retry_busy_foreground_chat(feature: str, exc: Exception) -> bool:
    return feature.startswith("chat_reply") and classify_provider_error(exc) == ProviderErrorKind.RATE_LIMIT


def is_transient_provider_error(exc: Exception) -> bool:
    return classify_provider_error(exc) in {
        ProviderErrorKind.RATE_LIMIT,
        ProviderErrorKind.TRANSIENT,
    }


def offset_provider_attempts(
    attempts: object,
    *,
    offset: int,
) -> list[LLMProviderAttempt]:
    if not isinstance(attempts, list):
        return []
    return [
        replace(attempt, attempt=attempt.attempt + offset)
        for attempt in attempts
        if isinstance(attempt, LLMProviderAttempt)
    ]


def summarize_provider_error(exc: Exception) -> str:
    text = " ".join(str(exc).split())
    text = re.sub(r"<[^>]+>", " ", text)
    text = " ".join(text.split())
    if len(text) > 240:
        text = text[:237].rstrip() + "..."
    return f"{type(exc).__name__}: {text}"
