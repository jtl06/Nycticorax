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


RESPONSE_STYLE = {
    "response_length": _any_of(r"\b(?:brevity|brief(?:er)?|short(?:er)?|concise|terse|long(?:er)?|detailed|length|verbose)\b"),
    "response_humor": _any_of(r"\b(?:humou?r(?:ous)?|jokes?|funny|funnier|witty|wit|sarcasm|sarcastic|playful|serious)\b"),
    "response_technical_depth": _any_of(r"\b(?:technical|depth|in-depth|beginner|advanced|expert|jargon|plain english|high-level)\b"),
}
_REPLY = _any_of(r"\b(?:answers?|repl(?:y|ies)|responses?|respond|explanations?|explain)\b")
STYLE_DURATION = _any_of(r"\bfor (?:the )?(?:next )?(?:\d+|one|a) (?:days?|weeks?)\b")
_STYLE_INTENT = _any_of(
    r"^(?:actually[,\s]+|please\s+)?(?:i (?:now |generally |usually |no longer )?(?:prefer|like|love|hate|want)|"
    r"my (?:preferred|default)|always|by default|from now on|going forward|remember|forget)\b",
    r"^(?:please )?(?:keep|give|make|use|answer|reply|respond|explain)\b.{0,80}\b(?:by default|from now on|going forward)\b",
)
_ONE_OFF = _any_of(
    r"\b(?:this (?:one|time|question|prompt)|just (?:once|now)|for now|today|right now)\b",
    r"\b(?:this|that|last|previous|one|a|an) (?:\w+ ){0,2}(?:answer|reply|response|explanation)\b",
)


def response_style_keys(text: str) -> set[str]:
    if not _REPLY.search(text):
        return set()
    return {key for key, pattern in RESPONSE_STYLE.items() if pattern.search(text)}


def _style_request(text: str) -> bool:
    return bool((_STYLE_INTENT.match(text) or STYLE_DURATION.match(text)) and not _ONE_OFF.search(text))


def response_style_evidence(clause: str, message: str, key: str) -> bool:
    """A quoted or clipped preference, even in feedback, is not the author's standing request."""
    return bool(
        _style_request(clause) and key in response_style_keys(clause)
        and clause.rstrip(".!;") in re.split(r"[.!?;]\s+|[.!;]$", message)
    )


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
_PROJECT_FOCUS = _any_of(
    r"\b(?:i['’]m|i am|we['’]re|we are) (?:currently )?(?:working on|building|testing|planning|focusing on)\b",
    r"\b(?:my|our) (?:current )?(?:focus|project|plan) (?:is|for)\b",
)


def topic_lifetime(clause: str) -> int | None:
    """Only an author's explicitly time-bounded project can become an automatic short-term note."""
    if not _PROJECT_FOCUS.search(clause):
        return None
    match = re.search(r"\bfor (?:the )?(?:next )?(\d{1,3}) (days?|weeks?)\b", clause, re.I)
    if match:
        days = int(match[1]) * (7 if match[2].lower().startswith("week") else 1)
        return min(days, 30)
    if re.search(r"\b(?:today|tonight|this afternoon|this morning)\b", clause, re.I):
        return 1
    if re.search(r"\b(?:this week|this weekend|for now|temporarily)\b", clause, re.I):
        return 7
    return None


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
    if _style_request(cleaned) and response_style_keys(cleaned):
        return False, "candidate"
    if (any(pattern.search(cleaned) for pattern in (_DURABLE, _LORE, _SHARED, _RETRACTION))
            or has_emoji_meaning_signal(cleaned) or topic_lifetime(cleaned)):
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
