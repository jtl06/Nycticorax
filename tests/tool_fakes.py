"""Offline model and tool wiring. Each test supplies just the collaborators it exercises."""
import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nycti.agent_trace import RunRecord
from nycti.chat.tool_io import Evidence, ToolExecutionResult, ToolOutcome, ToolStatus
from nycti.chat.tools.executor import ChatToolExecutor
from nycti.llm.tool_calls import LLMToolCall
from nycti.llm.types import LLMChatTurn, LLMUsage
from nycti.chat.tools.registry import TOOL_SPECS


class ScriptedTools:
    """Scripted tool batches still pass through the normal policy and scope filters."""

    def available_tool_names(self, scope):
        return frozenset(TOOL_SPECS)


class RecordingTools(ScriptedTools):
    """Records every executed call and answers it with ``respond``.

    ``respond`` may return ``None`` to leave a call unanswered (a partial batch)
    or raise to fail the whole batch.
    """

    def __init__(self, respond: Callable[[LLMToolCall], ToolOutcome | None]) -> None:
        self.respond = respond
        self.calls: list[LLMToolCall] = []
        self.outcomes: list[ToolOutcome] = []

    async def run(self, tool_calls, **_kwargs) -> list[ToolOutcome]:
        self.calls.extend(tool_calls)
        outcomes = [outcome for outcome in map(self.respond, tool_calls) if outcome is not None]
        self.outcomes.extend(outcomes)
        return outcomes

    @property
    def names(self) -> list[str]:
        return [call.name for call in self.calls]


class ScriptedModel:
    """Replays scripted chat turns, raising scripted exceptions, and records every request."""

    def __init__(self, *turns: LLMChatTurn | BaseException, delay_seconds: float = 0) -> None:
        self.turns = list(turns)
        self.delay_seconds = delay_seconds
        self.calls: list[dict[str, object]] = []

    async def complete_chat_turn(self, **kwargs) -> LLMChatTurn:
        # The turn loop appends later reads to its conversation after this call.
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        if not self.turns:
            raise AssertionError("Unexpected extra model call")
        turn = self.turns.pop(0)
        if isinstance(turn, BaseException):
            raise turn
        turn.usage.feature = str(kwargs["feature"])
        return turn

    @property
    def features(self) -> list[str]:
        return [str(call["feature"]) for call in self.calls]


class TelemetrySink:
    """Agent-run telemetry writer that keeps submitted runs in memory."""

    def __init__(self) -> None:
        self.runs: list[RunRecord] = []

    def submit(self, run: RunRecord, **_kwargs) -> bool:
        self.runs.append(run)
        return True


def tool_call(call_id: str, name: str, arguments: str = "{}") -> LLMToolCall:
    return LLMToolCall(call_id, name, arguments)


def chat_turn(text: str = "", *calls: LLMToolCall, finish_reason: str | None = None) -> LLMChatTurn:
    """A typed provider turn. An empty provider keeps run telemetry at ``unknown``."""
    usage = LLMUsage("chat_reply", "test-model", 100, 20, 120, 0.0, provider="")
    return LLMChatTurn(text, text, usage, list(calls), "", finish_reason or ("tool_calls" if calls else "stop"))


def offline_executor(**overrides) -> ChatToolExecutor:
    dependencies = {name: SimpleNamespace() for name in (
        "database", "llm_client", "market_data_client", "tavily_client", "memory_service",
        "channel_alias_service", "reminder_service", "bot",
    )}
    dependencies["settings"] = SimpleNamespace(channel_context_limit=12, openai_memory_model="cheap-model")
    executor = ChatToolExecutor(**(dependencies | overrides))
    executor.market_page_client = SimpleNamespace(get=AsyncMock(side_effect=ValueError("offline fixture")))
    return executor


def tool_outcome(
    call_id: str, tool_name: str, arguments: str, status: ToolStatus, content: str, *,
    latency_ms: int = 0, **data,
) -> ToolOutcome:
    spec = TOOL_SPECS.get(tool_name)
    return ToolOutcome(LLMToolCall(call_id, tool_name, arguments), ToolExecutionResult(content, status, **data),
                       latency_ms, spec.evidence if spec else Evidence.PRIVATE)


def reply_to(call: LLMToolCall, content: str, status: ToolStatus = ToolStatus.OK, **data) -> ToolOutcome:
    """Receipt for exactly ``call``, as a real runner would return it."""
    return tool_outcome(call.id, call.name, call.arguments, status, content, **data)
