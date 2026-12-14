from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal

WEB_SEARCH_TOOL_NAME = "web"
STOCK_QUOTE_TOOL_NAME = "quote"
MARKET_REPORT_TOOL_NAME = "market_report"
WATCHLIST_TOOL_NAME = "watchlist"
PRICE_HISTORY_TOOL_NAME = "price_hist"
ANNUAL_PERFORMANCE_TOOL_NAME = "annual_perf"
GET_CHANNEL_CONTEXT_TOOL_NAME = "channel_ctx"
IMAGE_SEARCH_TOOL_NAME = "img_search"
EXTRACT_URL_TOOL_NAME = "url_extract"
BROWSER_EXTRACT_TOOL_NAME = "browser_extract"
YOUTUBE_TRANSCRIPT_TOOL_NAME = "yt_transcript"
CREATE_REMINDER_TOOL_NAME = "reminder"
SEND_CHANNEL_MESSAGE_TOOL_NAME = "send_msg"
PYTHON_EXEC_TOOL_NAME = "calc"
DEEP_RESEARCH_TOOL_NAME = "deep_research"
MEMORY_SEARCH_TOOL_NAME = "memory_search"
REPORT_RESPONSE_ISSUE_TOOL_NAME = "report_issue"


@dataclass(frozen=True, slots=True)
class Argument:
    kind: Literal["string", "integer", "boolean", "array"]
    description: str = ""
    required: bool = False
    choices: tuple[str, ...] = ()
    maximum: int | None = None
    minimum: int | None = None

    def schema(self) -> dict[str, object]:
        # Strict providers require every key. Optional values are nullable.
        result: dict[str, object] = {"type": self.kind if self.required else [self.kind, "null"]}
        if self.kind == "array":
            result["items"] = Argument("string", required=True, choices=self.choices).schema()
        elif self.choices:
            result["enum"] = list(self.choices) if self.required else [*self.choices, None]
        if self.minimum is not None:
            result["minItems" if self.kind == "array" else "minimum"] = self.minimum
        if self.maximum is not None:
            result["maxItems" if self.kind == "array" else "maximum"] = self.maximum
        if self.description:
            result["description"] = self.description
        return result

    def parse_integer(self, value: str) -> int | None:
        try:
            number = int(value)
        except ValueError:
            return None
        if self.minimum is not None and number < self.minimum:
            return None
        if self.maximum is not None and number > self.maximum:
            return None
        return number


def parameters(**fields: Argument) -> dict[str, object]:
    return {
        "type": "object",
        "properties": {name: field.schema() for name, field in fields.items()},
        "required": list(fields),
        "additionalProperties": False,
    }


def build_chat_tools(
    enabled_names: Collection[str] | None = None,
    *,
    promoted_tool_names: Sequence[str] = (),
) -> list[dict[str, object]]:
    from nycti.chat.tools.registry import build_registered_tools

    return build_registered_tools(
        enabled_names,
        promoted_tool_names=promoted_tool_names,
    )
