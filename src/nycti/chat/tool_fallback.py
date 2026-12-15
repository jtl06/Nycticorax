from __future__ import annotations

import re

_MARKDOWN_LINK_RE = re.compile(r"\[([^\]\n]+)\]\(https?://[^\s)]+\)", re.IGNORECASE)
_LABELED_URL_RE = re.compile(r"(?i)(?:source\s+)?url:\s*https?://[^\s<>()]+")
_URL_RE = re.compile(r"https?://[^\s<>()]+", re.IGNORECASE)
RAW_MARKET_MARKERS = (
    "Twelve Data market quote for:", "Twelve Data price history for:",
    "Yahoo Finance current-session fallback for:", "Yahoo Finance extended-hours fallback for:",
    "Yahoo Finance public-company valuation for:", "Yahoo Finance price history for:",
    "Direct market page for:",
)
RESEARCH_PACKET_MARKERS = ("Web research evidence follows.", "Deep research evidence for:", "Economy-model reduction:")
_PREFIX_FALLBACKS = (
    ("Older Discord channel context (raw", "I fetched older channel context, but couldn't produce a clean final "
     "reply from it. Try asking for a narrower summary or exact detail."),
    ("Tavily extract for:", "I extracted the page content but couldn't produce a clean final reply from it. "
     "Please retry with a narrower ask."),
    ("YouTube transcript for:", "I extracted the YouTube transcript but couldn't produce a clean final reply "
     "from it. Please retry with a narrower question about the video."),
)


def is_raw_market_output(text: str) -> bool:
    return any(marker in text for marker in RAW_MARKET_MARKERS)


def is_research_packet(text: str) -> bool:
    return any(marker in text for marker in RESEARCH_PACKET_MARKERS)


def fallback_tool_result(tool_result: str, *, include_sources: bool = False, tool_name: str = "") -> str:
    if tool_name == "deep_research" or is_research_packet(tool_result):
        return "I found sources, but couldn't finish checking them well enough to give you a reliable answer."
    if is_raw_market_output(tool_result):
        return "I retrieved market data, but couldn't finish the requested analysis. Please retry."
    if tool_result.startswith("Tavily web results for:"):
        return _web_results_fallback(tool_result, include_sources=include_sources)
    for prefix, message in _PREFIX_FALLBACKS:
        if tool_result.startswith(prefix):
            return message
    return tool_result if include_sources else _strip_source_urls(tool_result)


def _web_results_fallback(tool_result: str, *, include_sources: bool) -> str:
    blocks = [block.strip() for block in tool_result.split("\n\n") if block.strip()]
    results = [_parse_result_block(block) for block in blocks[1:4]]
    if not results:
        return "I found web sources, but couldn't produce a clean final reply and there were no usable snippets."
    lines = ["I couldn't finish the normal synthesis, but the search results point to:"]
    lines.extend(f"- {title}: {_shorten(snippet, 150)}" if snippet else f"- {title}" for title, _, snippet in results)
    sources = ", ".join(f"[{_shorten(title, 42)}]({url})" for title, url, _ in results if title and url)
    if include_sources and sources:
        lines.append(f"Sources: {sources}")
    return "\n".join(lines)


def _parse_result_block(block: str) -> tuple[str, str, str]:
    lines = [line.strip() for line in block.splitlines() if line.strip()]
    prefix, separator, rest = lines[0].partition(". ")
    title = rest.strip() if separator and prefix.isdigit() else lines[0]
    url = lines[1] if len(lines) >= 2 and lines[1].startswith(("http://", "https://")) else ""
    return title, url, _shorten(" ".join(lines[2 if url else 1:]), 180)


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _strip_source_urls(text: str) -> str:
    cleaned = _URL_RE.sub("", _LABELED_URL_RE.sub("", _MARKDOWN_LINK_RE.sub(r"\1", text)))
    cleaned = re.sub(r"[ \t]+([.,;:!?])", r"\1", cleaned)
    return re.sub(r"(?m)^\s+$", "", cleaned).rstrip()
