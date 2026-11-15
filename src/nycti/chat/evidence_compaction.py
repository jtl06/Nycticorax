"""Lossless model-view deduplication; raw outcomes remain the evidence source."""
from collections.abc import Sequence

from nycti.chat.run_state import ToolOutcome, ToolStatus

READ_EVIDENCE_TOOLS = frozenset({
    "web", "url_extract", "browser_extract", "deep_research", "quote",
    "price_hist", "annual_perf", "yt_transcript",
})
MIN_REPEATED_BLOCK_CHARS = 256


def compact_tool_content(outcome: ToolOutcome, previous: Sequence[ToolOutcome]) -> str:
    content = outcome.model_content()
    if not _eligible(outcome):
        return content
    originals: dict[str, str] = {}
    for prior in previous:
        if _eligible(prior):
            for block in prior.model_content().split("\n\n"):
                if len(block) >= MIN_REPEATED_BLOCK_CHARS:
                    originals.setdefault(block, prior.call_id)
    blocks = content.split("\n\n")
    compact = []
    for block in blocks:
        source = originals.get(block)
        reference = f"[Exact repeated evidence: see tool call {source}.]" if source else ""
        compact.append(reference if reference and len(reference) < len(block) else block)
        if len(block) >= MIN_REPEATED_BLOCK_CHARS:
            originals.setdefault(block, outcome.call_id)
    return "\n\n".join(compact)


def _eligible(outcome: ToolOutcome) -> bool:
    return (outcome.status == ToolStatus.OK and outcome.tool_name in READ_EVIDENCE_TOOLS
            and "```" not in outcome.content and "~~~" not in outcome.content)
