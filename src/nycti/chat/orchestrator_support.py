from __future__ import annotations

import re
from typing import TYPE_CHECKING

from nycti.formatting import extract_think_content

if TYPE_CHECKING:
    from nycti.llm.types import LLMChatTurn

LENGTH_CONTINUATION_TOKEN_MARGIN = 0.92
TRAILING_CUSTOM_EMOJI_RE = re.compile(
    r"(?:^|\s)(?::[A-Za-z0-9_]{2,32}:|<a?:[A-Za-z0-9_]{2,32}:\d+>)\s*$"
)


def collect_reasoning(turn: LLMChatTurn) -> list[str]:
    parts: list[str] = []
    if turn.reasoning_content:
        parts.append(turn.reasoning_content)
    parts.extend(extract_think_content(turn.raw_text))
    return parts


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
