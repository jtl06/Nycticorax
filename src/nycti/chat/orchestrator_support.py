from __future__ import annotations

import re
from typing import TYPE_CHECKING

from nycti.chat.tools.schemas import STOCK_QUOTE_TOOL_NAME, WEB_SEARCH_TOOL_NAME
from nycti.formatting import extract_think_content

if TYPE_CHECKING:
    from nycti.llm.types import LLMChatTurn

LENGTH_CONTINUATION_TOKEN_MARGIN = 0.92
CURRENT_PRICE_REQUEST_RE = re.compile(
    r"\b(?:current\s+price|price\s+of|trading\s+at|last\s+traded|stock\s+(?:doing|price)|"
    r"(?:stock|shares?)\s+(?:now|today)|"
    r"how(?:'s|\s+is)\s+.+\s+(?:stock|ticker)\s+doing)\b",
    re.IGNORECASE,
)
TICKER_CANDIDATE_RE = re.compile(r"\b[A-Z][A-Z0-9.:-]{1,9}\b")
TRAILING_CUSTOM_EMOJI_RE = re.compile(
    r"(?:^|\s)(?::[A-Za-z0-9_]{2,32}:|<a?:[A-Za-z0-9_]{2,32}:\d+>)\s*$"
)
TERSE_MARKET_CALLBACK_RE = re.compile(
    r"^\s*[$]?[A-Z][A-Z0-9.-]{1,14}[!?.,]*\s*$"
)
MARKET_CONTEXT_SIGNAL_RE = re.compile(
    r"\b(?:stocks?|shares?|ticker|quote|market|watchlist|portfolio|trading|ipo)\b|"
    r"[$][A-Z][A-Z0-9.-]{0,9}\b",
    re.IGNORECASE,
)
TICKER_STOPWORDS = {
    "AI",
    "API",
    "CEO",
    "CFO",
    "CPU",
    "EPS",
    "ETF",
    "FY",
    "IPO",
    "LLM",
    "NASDAQ",
    "NYSE",
    "Q1",
    "Q2",
    "Q3",
    "Q4",
    "SEC",
    "USD",
}


def collect_reasoning(turn: LLMChatTurn) -> list[str]:
    parts: list[str] = []
    if turn.reasoning_content:
        parts.append(turn.reasoning_content)
    parts.extend(extract_think_content(turn.raw_text))
    return parts


def quote_verification_prompt_for_price_answer(
    *,
    request_text: str,
    answer_text: str,
    available_tool_names: set[str],
    used_tool_names: set[str],
    request_context_text: str = "",
    market_watchlist_symbols: tuple[str, ...] = (),
) -> str | None:
    if STOCK_QUOTE_TOOL_NAME not in available_tool_names or used_tool_names & {STOCK_QUOTE_TOOL_NAME, "market_report"}:
        return None
    if not CURRENT_PRICE_REQUEST_RE.search(request_text) and not is_terse_market_callback(
        request_text,
        context_text=request_context_text,
        has_active_watchlist=bool(market_watchlist_symbols),
    ):
        return None
    tickers = extract_ticker_candidates(answer_text) or extract_ticker_candidates(request_text)
    if not tickers:
        if WEB_SEARCH_TOOL_NAME not in available_tool_names:
            return None
        return (
            "This is a current price request for a company or instrument whose exact public ticker is still "
            "unverified. Search once for its current official listing and ticker, then call quote only for the "
            "source-supported symbol. Do not uppercase the company name into a guessed ticker or answer from stale "
            "public/private status."
        )
    return (
        "You are answering a current price request and identified a possible public ticker "
        f"({', '.join(tickers)}), but have not called quote yet. Call quote next for the likely ticker symbol; "
        "do not search again or answer before that quote result. Use only a source-supported symbol, never an "
        "uppercased company-name guess. If quote fails or resolves to the wrong instrument, explain that briefly."
    )


def is_terse_market_callback(
    request_text: str,
    *,
    context_text: str,
    has_active_watchlist: bool,
) -> bool:
    return bool(
        TERSE_MARKET_CALLBACK_RE.fullmatch(request_text)
        and (has_active_watchlist or MARKET_CONTEXT_SIGNAL_RE.search(context_text))
    )


def extract_ticker_candidates(text: str) -> tuple[str, ...]:
    candidates: list[str] = []
    for match in TICKER_CANDIDATE_RE.finditer(text):
        ticker = match.group(0).strip(".,:;()[]{}")
        if len(ticker) < 2 or ticker in TICKER_STOPWORDS:
            continue
        if (
            ticker.endswith(("-", ".", ":"))
            or ticker.startswith(("E-", "S-"))
            or re.fullmatch(r"[ES]\d+", ticker)
        ):
            continue
        if len(ticker) > 5 and not any(separator in ticker for separator in (".", ":", "/")):
            continue
        if any(char.isdigit() for char in ticker) and not any(char.isalpha() for char in ticker):
            continue
        if ticker not in candidates:
            candidates.append(ticker)
        if len(candidates) >= 3:
            break
    return tuple(candidates)


def increment_metric(metrics: dict[str, int | str] | None, key: str, amount: int = 1) -> None:
    if metrics is not None:
        metrics[key] = int(metrics.get(key, 0)) + amount


def should_continue_answer(turn: LLMChatTurn, *, max_tokens: int) -> bool:
    near_token_limit = bool(
        max_tokens > 0
        and turn.usage.completion_tokens
        >= int(max_tokens * LENGTH_CONTINUATION_TOKEN_MARGIN)
    )
    structurally_incomplete = looks_structurally_incomplete_answer(turn.text)
    if turn.finish_reason == "length":
        return not turn.text.strip() or near_token_limit or structurally_incomplete
    return near_token_limit or structurally_incomplete


def looks_structurally_incomplete_answer(text: str) -> bool:
    # CSI escape sequences contain '[' but do not open prose delimiters.
    stripped = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text).rstrip()
    if not stripped:
        return False
    stripped = TRAILING_CUSTOM_EMOJI_RE.sub("", stripped).rstrip()
    if not stripped:
        return False
    if stripped.count("```") % 2 or stripped.count("**") % 2:
        return True
    if stripped.count("(") > stripped.count(")") or stripped.count("[") > stripped.count("]"):
        return True
    return stripped[-1] in {",", ";", ":", "-", "/", "(", "[", "*", "$"}


def join_continuation_parts(parts: list[str]) -> str:
    return "\n".join(part.strip() for part in parts if part.strip())


def first_result_line(result: str) -> str:
    for line in result.strip().splitlines():
        cleaned = line.strip()
        if cleaned:
            return truncate_text(cleaned, 120)
    return "(empty)"


def append_raw_tool_trace(metrics: dict[str, int | str], raw_text: str) -> None:
    cleaned = raw_text.strip()
    if not cleaned or "<|tool_call" not in cleaned:
        return
    existing = str(metrics.get("raw_tool_trace", "")).strip()
    metrics["raw_tool_trace"] = existing + "\n\n---\n\n" + cleaned if existing else cleaned


def looks_like_tool_call_markup(text: str) -> bool:
    normalized = text.strip()
    return bool(
        normalized
        and (
            normalized.startswith("<|start|>")
            or "<|tool_calls_section_begin|>" in normalized
            or "<function_calls>" in normalized
            or "<|channel|>commentary to=" in normalized
        )
    )


def truncate_text(text: str, char_limit: int) -> str:
    if len(text) <= char_limit:
        return text
    return text[: max(char_limit - 20, 0)].rstrip() + "\n[truncated]"
