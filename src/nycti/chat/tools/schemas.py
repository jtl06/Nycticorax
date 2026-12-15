from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import MISSING, dataclass, field, fields
from functools import cache
import json
from typing import Any, Self, get_args, get_origin, get_type_hints
from types import UnionType

from nycti.formatting import parse_json_object_payload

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


def argument(description: str = "", *, default: Any = MISSING, choices: tuple[str, ...] = (),
             minimum: int | None = None, maximum: int | None = None, required: bool = False) -> Any:
    return field(default=default, metadata=dict(description=description, choices=choices, minimum=minimum,
                                               maximum=maximum, required=required or default is MISSING))


@dataclass(frozen=True, slots=True)
class Argument:
    name: str
    kind: str
    default: Any
    description: str
    choices: tuple[str, ...]
    minimum: int | None
    maximum: int | None
    required: bool

    def schema(self) -> dict[str, object]:
        result: dict[str, object] = {"type": self.kind if self.required else [self.kind, "null"]}
        if self.kind == "array":
            items = {"type": "string"}
            if self.choices:
                items["enum"] = list(self.choices)
            result["items"] = items
        elif self.choices:
            result["enum"] = list(self.choices) if self.required else [*self.choices, None]
        if self.minimum is not None:
            result["minItems" if self.kind == "array" else "minimum"] = self.minimum
        if self.maximum is not None:
            result["maxItems" if self.kind == "array" else "maximum"] = self.maximum
        if self.description:
            result["description"] = self.description
        return result

    def decode(self, value: Any) -> Any:
        if value is None or value is MISSING:
            if self.default is MISSING or (value is None and self.required):
                raise ValueError(self.name)
            return self.default
        if self.kind == "integer":
            value = int(str(value))
            size = value
        elif self.kind == "array":
            if not isinstance(value, (list, tuple)):
                raise ValueError(self.name)
            size = len(value)
            value = tuple(value)
        elif self.kind == "boolean":
            if not isinstance(value, bool):
                raise ValueError(self.name)
            return value
        else:
            if not isinstance(value, str):
                raise ValueError(self.name)
            if self.choices and value not in self.choices:
                raise ValueError(self.name)
            value = value.strip()
            if not value:
                if self.default is MISSING:
                    raise ValueError(self.name)
                return self.default
            size = len(value)
        if ((self.minimum is not None and size < self.minimum)
                or (self.maximum is not None and size > self.maximum)):
            raise ValueError(self.name)
        if self.kind == "array" and self.choices and any(item not in self.choices for item in value):
            raise ValueError(self.name)
        return value


class ToolInput:
    """One declaration for the provider schema and local decoding. Normalize only domain-specific inputs."""

    __slots__ = ()
    strict_json = False

    @classmethod
    @cache
    def arguments(cls) -> tuple[Argument, ...]:
        hints = get_type_hints(cls)
        kinds = {str: "string", tuple: "array", bool: "boolean", int: "integer"}
        result = []
        for item in fields(cls):
            annotation = hints[item.name]
            if get_origin(annotation) is UnionType:
                annotation = get_args(annotation)[0]
            kind = kinds[get_origin(annotation) or annotation]
            result.append(Argument(item.name, kind, item.default, **item.metadata))
        return tuple(result)

    @classmethod
    def schema(cls) -> dict[str, object]:
        props = {arg.name: arg.schema() for arg in cls.arguments()}
        return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}

    @classmethod
    def normalize(cls, payload: dict[str, Any]) -> None:
        pass

    @classmethod
    def parse(cls, arguments: str) -> Self | None:
        try:
            data = json.loads(arguments) if cls.strict_json else parse_json_object_payload(arguments)
            if not isinstance(data, dict):
                return None
            specs = cls.arguments()
            if cls.strict_json and data.keys() - {arg.name for arg in specs}:
                return None
            cls.normalize(data)
            return cls(**{arg.name: arg.decode(data.get(arg.name, MISSING)) for arg in specs})
        except (TypeError, ValueError, OverflowError):
            return None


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
