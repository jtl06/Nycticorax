from __future__ import annotations

from typing import TYPE_CHECKING

from nycti.chat.evidence import compact_tool_content
from nycti.chat.tool_io import ToolOutcome
from nycti.llm.responses_adapter import RESPONSES_OUTPUT_ITEMS_KEY

if TYPE_CHECKING:
    from nycti.chat.run_state import AgentRun
    from nycti.llm.types import LLMChatTurn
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
    for outcome in outcomes:
        model_content = compact_tool_content(outcome, run.outcomes)
        run.record_outcome(outcome, model_chars=len(model_content))
        run.messages.append(
            {
                "role": "tool",
                "tool_call_id": outcome.call.id,
                "name": outcome.call.name,
                "content": model_content,
            }
        )
