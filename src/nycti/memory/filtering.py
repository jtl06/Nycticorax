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


_LOW_VALUE = _any_of(r"(?:lol|lmao|lmfao|ok|okay|nice|cool|bet|yup|nope|same|true|wtf|(?:ha){2,})[!. ]*")
_TRANSIENT = _any_of(
    r"\bfree (?:phone|iphone|apple watch|watch)\b",
    r"\b(?:deals?|promotions?|promo|discounts?|coupons?|offers?|trade[- ]?in)\b",
    r"\b(?:official|product) page links?\b",
    r"\b(?:phone|data|carrier|cell)\s+plans?\b",
    r"\bfilter(?:ed|ing)? out\b.*\b(?:plans?|carriers?|networks?)\b",
)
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
_DURABLE = _any_of(
    r"\b(?:i like|i love|i hate|i prefer|my favorite)\b",
    r"\b(?:i want|i'm aiming for|i am aiming for|my goal is|i'm trying to|i am trying to)\b",
    r"\b(?:applying to|interviewing for|recruiting for|trying to get|want to get)\b",
    r"\b(?:i work at|i study|i'm studying|i am studying|my job is|my major is)\b",
    r"\b(?:i go by|call me|my name is|i'm from|i am from)\b",
    r"\b(?:i use|i mainly use|i usually use|i always use)\b",
    r"\bwe (?:always|usually|tend to|play|watch|meet)\b",
    r"\b(?:i am|i'm|i’ve been|i have been) working on\b",
    r"\b(?:i(?:'m| am)?|we(?:'re| are)?|my|our)\b.{0,50}\b(?:project|deadline|launch|shipping|building|working on)\b",
    r"\b(?:i|we|my|our)\b.{0,50}\b(?:next week|every friday|recurring|monthly|weekly|daily|every week)\b",
    r"\b(?:i no longer|i switched|i changed|my .{1,40} is)\b",
    r"\b(?:remember|keep in mind|from now on|until further notice)\b",
    r"(?:^|(?<=[.!])\s+)i(?:'m| am| have|\s+[a-z][a-z'-]*)\b[^?]*(?:[.!]|$)",
)
_LORE = _any_of(
    r"\b(?:we|our server|this server|everyone here)\s+(?:always|usually|calls?|refers?|treats?|considers?)\b",
    r"\b(?:server lore|running joke|inside joke|guild tradition|server tradition)\b",
)
_EMOJI = r"(?:<a?:[A-Za-z0-9_]{2,32}:\d+>|:[A-Za-z0-9_]{2,32}:)"
CUSTOM_EMOJI_TOKEN = re.compile(_EMOJI)
_MEANING = _any_of(
    _EMOJI + r".{0,80}\b(?:means?|represents?|is for|is used for|use it (?:for|when))\b",
    r"\b(?:we use|use|using)\b.{0,40}" + _EMOJI + r".{0,80}\b(?:for|when|to mean)\b",
)
_SHARED = _any_of(
    r"\b(?:server|guild)[ -]?wide\b|\b(?:our|the)\s+(?:shared|default)\s+(?:watchlist|list|report|setting|preference)\b",
    r"\b(?:for|in)\s+(?:this|the|our)\s+(?:server|guild)\b|\b(?:everyone|anyone)\s+(?:here|in (?:this|the) server)\b",
    r"\b(?:from now on|going forward|for future)\b.{0,80}"
    r"\b(?:market|stock|sector|earnings)?\s*(?:reports?|updates?|queries|summaries)\b",
)
_LEGACY_MARKET = _any_of(
    r"\b(?:future|default|shared|server|guild|watchlist)\b.{0,100}\b(?:market|stock|ticker|report|query|track)\b",
    r"\b(?:include|track|add)\b.{0,100}\b(?:future market|market report|watchlist)\b",
)
_WORKING = _any_of(
    r"\b(?:remember|keep (?:this|that) in mind).{0,60}"
    r"\b(?:temporar(?:y|ily)|for (?:the )?next|for \d+ (?:days?|weeks?)|until)\b",
    r"\buntil further notice\b",
)
_RETRACTION = _any_of(
    r"\bforget\b",
    r"\b(?:i|we|my|our)\b.{0,60}\b(?:no longer|not anymore|isn't true anymore|is not true anymore)\b",
    r"\b(?:i|we)\s+(?:stopped|quit|left|switched from|changed from)\b",
)


def contains_sensitive_pattern(text: str) -> bool:
    return _SENSITIVE.search(text) is not None


def contains_transient_memory_pattern(text: str) -> bool:
    return _TRANSIENT.search(text) is not None


def mentions_ticker(text: str, symbol: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9])\$?{re.escape(symbol)}(?![A-Za-z0-9])", text, re.I) is not None


def has_guild_lore_signal(text: str) -> bool:
    return (_LORE.search(text) is not None and not contains_sensitive_pattern(text)) or has_emoji_meaning_signal(text)


def has_emoji_meaning_signal(text: str) -> bool:
    cleaned = " ".join(text.split())
    return (CUSTOM_EMOJI_TOKEN.search(cleaned) is not None and _MEANING.search(cleaned) is not None
            and not contains_sensitive_pattern(cleaned))


def has_guild_shared_configuration_signal(text: str) -> bool:
    return _SHARED.search(text) is not None and not contains_sensitive_pattern(text)


def is_legacy_market_configuration(*, summary: str, source_excerpt: str, tags: list[str] | None) -> bool:
    """Identify old market-report settings, never their visibility."""
    text = " ".join((summary, source_excerpt, " ".join(tags or []))).strip()
    return (not contains_sensitive_pattern(text) and _LEGACY_MARKET.search(text) is not None
            and re.search(r"\b(?:market|stocks?|tickers?|watchlist)\b", text, re.I) is not None)


def has_explicit_working_memory_directive(text: str) -> bool:
    return _WORKING.search(text) is not None


def has_memory_retraction_signal(text: str) -> bool:
    return _RETRACTION.search(text) is not None


def should_skip_memory_extraction(text: str, *, correction_context: bool = False) -> tuple[bool, str]:
    """Cost gate only. Correction bypasses relevance, never privacy or transience."""
    cleaned = " ".join(text.split())
    if not cleaned:
        return True, "empty"
    if contains_sensitive_pattern(cleaned):
        return True, "sensitive"
    if contains_transient_memory_pattern(cleaned):
        return True, "transient"
    if correction_context:
        return False, "explicit_correction"
    if any(pattern.search(cleaned) for pattern in (_DURABLE, _LORE, _SHARED, _RETRACTION)) or has_emoji_meaning_signal(cleaned):
        return False, "candidate"
    return True, "low_value" if len(cleaned) < 5 or _LOW_VALUE.fullmatch(cleaned) else "no_durable_signal"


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
