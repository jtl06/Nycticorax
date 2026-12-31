"""Recovery must not publish provider packets or a model's attempted echo of them."""
from __future__ import annotations

from typing import TYPE_CHECKING

from nycti.chat.tool_io import ToolStatus

if TYPE_CHECKING:
    from nycti.chat.run_state import AgentRun

_PACKET_MARKERS = (
    "Twelve Data market quote for:", "Twelve Data price history for:",
    "Yahoo Finance current-session fallback for:", "Yahoo Finance extended-hours fallback for:",
    "Yahoo Finance public-company valuation for:", "Yahoo Finance price history for:",
    "Yahoo Finance annual performance for ", "Direct market page for:",
    "Web research evidence follows.", "Deep research evidence for:", "Economy-model reduction:",
    "Exa web results for:", "Tavily web results for:", "Tavily extract for:", "Tavily image results for:",
    "YouTube transcript for:", "YouTube transcript evidence for:", "YouTube transcript summary for:",
    "Older Discord channel context (", "Visible memory matches follow.", "; owner_user_id=",
    "Now correct the answer without dwelling on the log.",
)


def looks_like_raw_tool_dump(text: str) -> bool:
    return any(marker in text for marker in _PACKET_MARKERS)


def fallback_text(run: AgentRun) -> str:
    """Only handlers can opt into delivery. A new tool needs no deny-list entry."""
    current = run.outcomes[run.reply_from:]
    if any(o.result.receipt or o.result.proposal is not None for o in current):
        return ""  # Delivery adds the server's exact receipts and action cards.
    successful = [o for o in current if o.result.status == ToolStatus.OK]
    names = {o.call.name for o in successful}
    if "deep_research" in names:
        return "I found sources, but couldn't finish checking them well enough to give you a reliable answer."
    if names & {"quote", "price_hist", "annual_perf"}:
        return "I retrieved market data, but couldn't finish the requested analysis. Please retry."
    for outcome in reversed(successful):
        reply = outcome.result.fallback_reply
        if reply and not looks_like_raw_tool_dump(reply):
            return reply
    if "channel_ctx" in names:
        return "I fetched older channel context, but couldn't produce a clean final reply from it."
    if "report_issue" in names:
        return "Logged the earlier response for review. I couldn't finish the correction."
    return "I couldn't generate a clean reply from that request. Try rephrasing it a bit."
