from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from enum import Enum, auto
from dataclasses import MISSING, dataclass, field, fields
from functools import cache
from typing import TYPE_CHECKING, Any, Self, get_args, get_origin, get_type_hints
from time import perf_counter
from types import UnionType

from nycti.chat.tool_io import Evidence as Evidence, RequestScope, ToolExecutionResult, ToolStatus
from nycti.llm.payloads import parse_json_object_payload
from nycti.timing import elapsed_ms

if TYPE_CHECKING:
    from nycti.chat.tools.executor import ChatToolExecutor

WEB_SEARCH_TOOL_NAME = "web"
STOCK_QUOTE_TOOL_NAME = "quote"
MARKET_REPORT_TOOL_NAME = "market_report"
WATCHLIST_TOOL_NAME = "watchlist"
PRICE_HISTORY_TOOL_NAME = "price_hist"
ANNUAL_PERFORMANCE_TOOL_NAME = "annual_perf"
GET_CHANNEL_CONTEXT_TOOL_NAME = "channel_ctx"
IMAGE_SEARCH_TOOL_NAME = "img_search"
EXTRACT_URL_TOOL_NAME = "url_extract"
YOUTUBE_TRANSCRIPT_TOOL_NAME = "yt_transcript"
CREATE_REMINDER_TOOL_NAME = "reminder"
SEND_CHANNEL_MESSAGE_TOOL_NAME = "send_msg"
PYTHON_EXEC_TOOL_NAME = "calc"
DEEP_RESEARCH_TOOL_NAME = "deep_research"
MEMORY_SEARCH_TOOL_NAME = "memory_search"
PROFILE_UPDATE_TOOL_NAME = "profile_update"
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
            items: dict[str, object] = {"type": "string"}
            if self.choices:
                items["enum"] = list(self.choices)
            result["items"] = items
        elif self.choices:
            result["enum"] = list(self.choices) if self.required else [*self.choices, None]
        lower, upper = {"array": ("minItems", "maxItems"), "string": ("minLength", "maxLength")}.get(
            self.kind, ("minimum", "maximum"),
        )
        if self.minimum is not None:
            result[lower] = self.minimum
        if self.maximum is not None:
            result[upper] = self.maximum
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


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolInput:
    """One declaration for the provider schema and local decoding. Normalize only domain-specific inputs."""

    strict_json = False

    @property
    def lookup_only(self) -> bool:
        """Mixed tools can keep steering open for a pure lookup. Never grants tool access."""
        return False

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
        return cls.from_payload(parse_json_object_payload(arguments, strict=cls.strict_json))

    @classmethod
    def from_payload(cls, payload: object) -> Self | None:
        if not isinstance(payload, dict):
            return None
        data = payload.copy()
        try:
            specs = cls.arguments()
            if cls.strict_json and data.keys() - {arg.name for arg in specs}:
                return None
            cls.normalize(data)
            return cls(**{arg.name: arg.decode(data.get(arg.name, MISSING)) for arg in specs})
        except (TypeError, ValueError, OverflowError):
            return None


def argument_values(payload: dict[str, object], field: str, plural: str) -> list[str]:
    # Accept older calls with the singular argument, after any batched values.
    batch = payload.get(plural)
    values = [str(item).strip() for item in batch if item is not None] if isinstance(batch, list) else []
    if single := optional_string(payload, field):
        values.append(single)
    return values


def optional_string(payload: dict[str, object], field: str) -> str | None:
    value = payload.get(field)
    if value is None:
        return None
    return str(value).strip() or None


def scoped(runtime: ChatToolExecutor, scope: RequestScope) -> bool:
    return scope.isolated is None and scope.guild_id is not None and scope.channel_id is not None


def with_discord(runtime: ChatToolExecutor, scope: RequestScope) -> bool:
    return scoped(runtime, scope) and runtime.bot is not None


def with_message(runtime: ChatToolExecutor, scope: RequestScope) -> bool:
    return with_discord(runtime, scope) and scope.source_message_id is not None


def prices(runtime: ChatToolExecutor, scope: RequestScope) -> bool:
    primary = runtime.market_data_client
    return runtime.yahoo_finance_client is not None or (primary is not None and bool(getattr(primary, "api_key", True)))


class Schedule(Enum):
    INDEPENDENT = auto()
    SETTINGS = auto()  # Ordered, committed mutations, not action proposals.
    AFTER_SETTINGS = auto()


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    handler: Callable[..., Awaitable[ToolExecutionResult]]
    available: Callable[[ChatToolExecutor, RequestScope], bool]
    read_only: bool
    timeout_seconds: float
    evidence: Evidence = Evidence.PRIVATE
    schedule: Schedule = Schedule.INDEPENDENT
    once_per_run: bool = False
    budget_cost_units: int = 1
    min_work_seconds_to_start: float = 0.0
    fallback: str = "Explain the failed tool result briefly and answer from available context."


    metric: str = ""  # Emit matching duration and count for completed calls.
    counter: str = "count"
    record_status: bool = False
    inputs: type[ToolInput] = field(init=False)

    def __post_init__(self) -> None:
        # Resolve once at registration; schema and dispatch cannot pick different parsers.
        if self.timeout_seconds <= 0 or self.budget_cost_units < 1 or self.min_work_seconds_to_start < 0:
            raise ValueError(f"Invalid execution limits for tool {self.name}")
        if self.read_only and self.schedule is Schedule.SETTINGS:
            raise ValueError(f"Read-only tool cannot commit settings: {self.name}")
        inputs = get_type_hints(self.handler)["payload"]
        if not issubclass(inputs, ToolInput):
            raise TypeError(f"{self.name} requires a ToolInput payload")
        if not self.read_only and not inputs.strict_json:
            raise ValueError(f"Stateful tool must require an exact JSON object: {self.name}")
        inputs.arguments()
        object.__setattr__(self, "inputs", inputs)

    @property
    def parameters(self) -> dict[str, object]:
        return self.inputs.schema()

    def parse_arguments(self, arguments: str) -> ToolInput | None:
        return self.inputs.parse(arguments)

    def allows_steering(self, arguments: str) -> bool:
        return self.read_only or bool((payload := self.parse_arguments(arguments)) and payload.lookup_only)

    async def invoke(self, runtime: ChatToolExecutor, arguments: str, scope: RequestScope) -> ToolExecutionResult:
        """Admission, validation and timeout are the same for live and replayed provider calls."""
        if not self.available(runtime, scope):
            return ToolExecutionResult(f"`{self.name}` is unavailable for this request.", ToolStatus.ERROR)
        payload = self.parse_arguments(arguments)
        if payload is None:
            return ToolExecutionResult.invalid_arguments(f"Tool arguments were invalid for `{self.name}`.")
        start = perf_counter()
        try:
            result = await asyncio.wait_for(self.handler(runtime, payload, scope), timeout=self.timeout_seconds)
        except TimeoutError:
            return ToolExecutionResult(
                f"{self.name} failed because it exceeded its {self.timeout_seconds:g}s timeout.",
                ToolStatus.ERROR, metrics={"tool_timeout_count": 1}, retryable=True,
            )
        if self.metric:
            result.metrics[f"{self.metric}_ms"] = elapsed_ms(start)
            result.metrics.setdefault(f"{self.metric}_{self.counter}", 1)
            if self.record_status:
                result.metrics[f"{self.metric}_status"] = result.status.value
        result.content = result.content.strip()
        return result

    def openai_schema(self) -> dict[str, object]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
                "strict": True,
            },
        }
