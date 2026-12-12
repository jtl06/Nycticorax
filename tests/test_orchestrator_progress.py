from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from nycti.chat.orchestrator import ChatOrchestrator
from nycti.chat.run_state import AgentBudget, ToolOutcome, ToolStatus
from nycti.progress import ResponseProgressPhase


class OrchestratorProgressTests(unittest.IsolatedAsyncioTestCase):
    async def test_summary_scope_rejects_even_a_model_requested_write(self) -> None:
        orchestrator = object.__new__(ChatOrchestrator)
        orchestrator.settings = SimpleNamespace(max_completion_tokens=700)
        orchestrator.llm_client = SimpleNamespace(
            provider_capabilities=SimpleNamespace(name="test"),
            complete_chat_turn=AsyncMock(side_effect=[
                _turn(tool_calls=[_tool_call("call-1", "watchlist", '{"action":"reset"}')]),
                _turn(text="Summary."),
            ]),
        )
        orchestrator.tool_runner = SimpleNamespace(run=AsyncMock())
        orchestrator.agent_budget = AgentBudget()
        metrics = {}
        await orchestrator.run_chat_with_tools(
            chat_model="test-model", messages=[{"role": "user", "content": "Summarize."}],
            guild_id=1, channel_id=2, user_id=3, source_message_id=4, request_text="Summarize.",
            metrics=metrics, tool_allowlist=frozenset(),
        )
        self.assertEqual(0, metrics["exposed_tool_count"])
        self.assertEqual(1, metrics["unauthorized_tool_call_count"])
        orchestrator.tool_runner.run.assert_not_awaited()

    async def test_tool_flow_reports_real_agent_phases(self) -> None:
        turns = [
            _turn(tool_calls=[_tool_call("call-1", "web", '{"query":"current release"}')]),
            _turn(text="Grounded answer."),
        ]
        orchestrator = object.__new__(ChatOrchestrator)
        orchestrator.settings = SimpleNamespace(max_completion_tokens=700)
        orchestrator.llm_client = SimpleNamespace(
            provider_capabilities=SimpleNamespace(name="test"),
            complete_chat_turn=AsyncMock(side_effect=turns),
        )
        orchestrator.tool_runner = _ToolRunner()
        orchestrator.agent_budget = AgentBudget()
        progress = _ProgressRecorder()

        text, _ = await orchestrator.run_chat_with_tools(
            chat_model="test-model",
            messages=[{"role": "user", "content": "What is the current release?"}],
            guild_id=None,
            channel_id=None,
            user_id=1,
            source_message_id=None,
            request_text="What is the current release?",
            metrics=None,
            progress=progress,
        )

        self.assertEqual("Grounded answer.", text)
        self.assertEqual(
            [
                ResponseProgressPhase.MODEL,
                ResponseProgressPhase.TOOLS,
                ResponseProgressPhase.MODEL,
                ResponseProgressPhase.COMPOSING,
            ],
            progress.phases,
        )
        self.assertEqual([("web",)], progress.tool_batches)


class _ProgressRecorder:
    def __init__(self) -> None:
        self.phases: list[ResponseProgressPhase] = []
        self.tool_batches: list[tuple[str, ...]] = []

    async def advance(
        self,
        phase: ResponseProgressPhase,
        *,
        tool_names: Sequence[str] = (),
        symbol_count: int = 0,
    ) -> None:
        self.phases.append(phase)
        if tool_names:
            self.tool_batches.append(tuple(tool_names))


class _ToolRunner:
    async def run(self, tool_calls: list[object], **_kwargs: object) -> list[ToolOutcome]:
        return [
            ToolOutcome(
                call_id=str(getattr(call, "id")),
                tool_name=str(getattr(call, "name")),
                arguments=str(getattr(call, "arguments")),
                status=ToolStatus.OK,
                content="Current release evidence.",
            )
            for call in tool_calls
        ]


def _tool_call(call_id: str, name: str, arguments: str) -> object:
    return SimpleNamespace(id=call_id, name=name, arguments=arguments)


def _turn(*, text: str = "", tool_calls: list[object] | None = None) -> object:
    return SimpleNamespace(
        text=text,
        raw_text=text,
        usage=SimpleNamespace(
            feature="chat_reply",
            model="test-model",
            provider="test",
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            estimated_cost_usd=0.0,
        ),
        tool_calls=tool_calls or [],
        reasoning_content="",
        finish_reason="stop",
    )


if __name__ == "__main__":
    unittest.main()
