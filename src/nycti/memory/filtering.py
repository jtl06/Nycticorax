from __future__ import annotations

import math
import re
from collections import Counter

PERSONAL_TICKER = "stock_ticker_interest_"
SHARED_TICKER = "shared_market_report_ticker_"
TICKER_PREFIXES = (PERSONAL_TICKER, SHARED_TICKER)
TICKER_SYMBOL_RE = re.compile(r"[A-Z][A-Z0-9]{0,8}(?:[.-][A-Z0-9]{1,4})?")
ALLOWED_MEMORY_CATEGORIES = {"preference", "plan", "project", "lore"}
STOPWORDS = frozenset(
    "a an and are at be but for from have i if in is it its just me my of on or our so that the this "
    "to we with you your".split()
)


def _any_of(*patterns: str) -> re.Pattern[str]:
    return re.compile("|".join(patterns), re.IGNORECASE)


RESPONSE_STYLE = frozenset({"response_length", "response_humor", "response_technical_depth"})
CUSTOM_EMOJI_TOKEN = re.compile(r"<a?:([A-Za-z0-9_]{2,32}):\d+>|:([A-Za-z0-9_]{2,32}):")
_SENSITIVE = _any_of(
    r"\b(?:password|passcode|api[\s_-]?key|secret|token|private key|seed phrase)\b",
    r"\b(?:ssn|social security|credit card|debit card|cvv)\b",
    r"(?-i:sk-[A-Za-z0-9]{12,})",
    r"\b\d{3}-\d{2}-\d{4}\b",
    r"\b(?:own|hold|holding|bought|sold)\s+\d+(?:\.\d+)?\s+(?:shares?|contracts?)\b",
    r"\b(?:position size|cost basis|account balance|brokerage account)\b",
    r"\b(?:net worth|annual income|salary|compensation|rsus?|vesting|financial goal|retirement wealth)\b",
    r"\b(?:weighs?|body weight|medical condition|diagnos(?:is|ed)|medication|health condition)\b",
    r"\b(?:converting|converted|conversion)\s+to\s+(?:islam|christianity|judaism|hinduism|buddhism)\b",
    r"\b(?:cannot|can't|may not)\s+trade\b",
)


def contains_sensitive_pattern(text: str) -> bool:
    return _SENSITIVE.search(text) is not None


def eligible_memory_text(text: str) -> bool:
    """The extractor decides relevance. Don't send secrets or bare reactions to it."""
    return not contains_sensitive_pattern(text) and any(ch.isalnum() for ch in CUSTOM_EMOJI_TOKEN.sub("", text))


def mentions_ticker(text: str, symbol: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9])\$?{re.escape(symbol)}(?![A-Za-z0-9])", text, re.I) is not None


def tokenize(text: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]{3,}", text.lower())
    return [token for token in tokens if token not in STOPWORDS]


def lexical_similarity(query: str | Counter[str], candidate: str, tags: list[str] | None = None) -> float:
    query_counts = Counter(tokenize(query)) if isinstance(query, str) else query
    candidate_tokens = tokenize(candidate)
    if not query_counts or not candidate_tokens:
        return 0.0

    candidate_counts = Counter(candidate_tokens + tokenize(" ".join(tags or [])))
    common = sum(min(query_counts[token], candidate_counts[token]) for token in query_counts)
    magnitude = math.sqrt(sum(value * value for value in query_counts.values())) * math.sqrt(
        sum(value * value for value in candidate_counts.values())
    )
    return common / magnitude if magnitude else 0.0
