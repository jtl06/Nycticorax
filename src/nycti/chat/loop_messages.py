from __future__ import annotations

from typing import TYPE_CHECKING

from nycti.chat.evidence_compaction import compact_tool_content
from nycti.chat.orchestrator_support import looks_like_raw_tool_dump
from nycti.chat.run_state import AgentRun, EvidenceMode, ToolOutcome, ToolStatus
from nycti.chat.tool_fallback import fallback_tool_result
from nycti.llm.responses_adapter import RESPONSES_OUTPUT_ITEMS_KEY
from nycti.agent_trace import project_tool_metrics

if TYPE_CHECKING:
    from nycti.llm.client import LLMChatTurn
    from nycti.llm.tool_calls import LLMToolCall



def append_assistant_tool_call_message(
    messages: list[dict[str, object]],
    turn: LLMChatTurn,
) -> None:
    messages.append(build_assistant_turn_message(turn))


def build_assistant_turn_message(turn: LLMChatTurn) -> dict[str, object]:
    message: dict[str, object] = {
        "role": "assistant",
        "content": turn.text,
    }
    tool_calls = [
        {
            "id": call.id,
            "type": "function",
            "function": {"name": call.name, "arguments": call.arguments},
        }
        for call in turn.tool_calls
    ]
    if tool_calls:
        message["tool_calls"] = tool_calls
    response_output_items = getattr(turn, "response_output_items", [])
    if response_output_items:
        message[RESPONSES_OUTPUT_ITEMS_KEY] = response_output_items
    return message


def append_skipped_tool_result(
    run: AgentRun,
    tool_call: LLMToolCall,
    *,
    reason: str,
) -> None:
    run.messages.append(
        {
            "role": "tool",
            "tool_call_id": tool_call.id,
            "name": tool_call.name,
            "content": reason,
        }
    )


def append_tool_outcomes(
    run: AgentRun,
    outcomes: list[ToolOutcome],
) -> None:
    metrics = run.metrics
    for outcome in outcomes:
        model_content = compact_tool_content(outcome, run.outcomes)
        run.record_outcome(outcome)
        run.messages.append(
            {
                "role": "tool",
                "tool_call_id": outcome.call_id,
                "name": outcome.tool_name,
                "content": model_content,
            }
        )
        if metrics is not None:
            project_tool_metrics(metrics, outcome, len(model_content))


def fallback_text(run: AgentRun, raw_text: str = "") -> str:
    if raw_text and looks_like_raw_tool_dump(raw_text):
        return fallback_tool_result(
            raw_text,
            include_sources=run.evidence_mode == EvidenceMode.CITED,
        )
    successful_outcomes = [
        outcome
        for outcome in run.outcomes
        if outcome.status == ToolStatus.OK and outcome.content
    ]
    if successful_outcomes:
        outcome = max(successful_outcomes, key=_fallback_outcome_rank)
        return fallback_tool_result(
            outcome.content,
            tool_name=outcome.tool_name,
            include_sources=run.evidence_mode == EvidenceMode.CITED,
        )
    return "I couldn't generate a clean reply from that request. Try rephrasing it a bit."


def _fallback_outcome_rank(outcome: ToolOutcome) -> tuple[int, int, int]:
    """Prefer structured/specialized evidence over a late broad-search dump."""

    priority = {
        "deep_research": 100,
        "annual_perf": 95,
        "quote": 90,
        "price_hist": 90,
        "calc": 85,
        "url_extract": 75,
        "browser_extract": 75,
        "yt_transcript": 70,
        "channel_ctx": 65,
        "memory_search": 60,
        "web": 20,
        "img_search": 10,
    }.get(outcome.tool_name, 50)
    coverage = int(outcome.metrics.get("stock_quote_success_symbol_count", 0))
    return priority, coverage, len(outcome.content)
